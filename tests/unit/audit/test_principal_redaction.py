"""
Motet - Audit principal redaction tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Deleting a person's data redacts their id on the project's audit rows.
    The stand-in is stable for one person in one tenant and differs across
    people and tenants. The redaction event goes to the tenant's audit
    stream and to the platform's stream for tenants' rows (only the latter
    while the tenant's Valkey sleeps); a Valkey that is down fails it. The
    ingest reads it as a redaction row and applies it where it stands in
    the batch: upserts before it are written first, upserts after it later,
    and a batch of redactions alone neither creates partitions nor fills
    roots.

Dependencies:
    - motet.core.audit.events: ``redact_principal``, ``redacted_principal_id``
    - motet.core.audit.store: ``row_from_event``, ``write_rows``, ``REDACT_SQL``

Usage:
    pytest tests/unit/audit/test_principal_redaction.py -q

Notes:
    - The database is a recording fake: the SQL's effect on real rows is the
      audit database's; these tests hold the order and the parameters.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from motet.core.audit import events as ev
from motet.core.audit import store


class _Stream:
    def __init__(self, asleep: bool = False, down: bool = False) -> None:
        self.added: List[Tuple[str, Dict[str, str]]] = []
        self.asleep = asleep
        self.down = down

    def xadd(self, key: str, fields: Dict[str, str], **_kw: Any) -> str:
        if self.down:
            raise ConnectionError("Error 111 connecting to Valkey")
        if self.asleep and not key.startswith("platform:"):
            raise RuntimeError("ASLEEP tenant 'acme''s Valkey is asleep")
        self.added.append((key, dict(fields)))
        return "1-0"


def _use(monkeypatch: pytest.MonkeyPatch, stream: _Stream) -> _Stream:
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: stream)
    return stream


def test_the_stand_in_is_stable_one_way_and_per_tenant() -> None:
    ada = ev.redacted_principal_id("acme", "ada")
    assert ada == ev.redacted_principal_id("acme", "ada")
    assert ada.startswith(ev.REDACTED_PREFIX) and len(ada) == len(ev.REDACTED_PREFIX) + 32
    assert "ada" not in ada[len(ev.REDACTED_PREFIX):]
    assert ada != ev.redacted_principal_id("acme", "bo")
    assert ada != ev.redacted_principal_id("globex", "ada")


def test_the_redaction_goes_to_both_streams_that_carry_the_tenants_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _use(monkeypatch, _Stream())
    stand_in = ev.redact_principal("acme", "research", "ada")
    assert stand_in == ev.redacted_principal_id("acme", "ada")
    assert [key for key, _ in stream.added] == ["acme:audit:events", "platform:audit:events:tenants"]
    for _key, fields in stream.added:
        assert (fields["kind"], fields["tenant_id"], fields["project_id"], fields["principal_id"]) == (
            ev.KIND_REDACT_PRINCIPAL, "acme", "research", "ada")
        assert fields["created_at"]


def test_a_sleeping_tenant_gets_the_redaction_on_the_platforms_stream_only(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _use(monkeypatch, _Stream(asleep=True))
    ev.redact_principal("acme", "research", "ada")
    assert [key for key, _ in stream.added] == ["platform:audit:events:tenants"]


def test_a_redaction_that_cannot_be_appended_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _Stream(down=True))
    with pytest.raises(ConnectionError):
        ev.redact_principal("acme", "research", "ada")
    with pytest.raises(ValueError):
        ev.redact_principal("acme", "", "ada")


def test_the_ingest_reads_a_redaction_and_drops_one_that_names_too_little() -> None:
    fields = {"v": "1", "kind": ev.KIND_REDACT_PRINCIPAL, "tenant_id": "acme", "project_id": "research",
              "principal_id": "ada", "created_at": "2026-11-30T15:00:00"}
    row = store.row_from_event(fields)
    assert row is not None and row[store.REDACT] is True
    assert (row["tenant_id"], row["project_id"], row["principal_id"]) == ("acme", "research", "ada")
    assert row["redacted"] == ev.redacted_principal_id("acme", "ada")
    assert row["before"] == store.parse_created_at("2026-11-30T15:00:00")
    for missing in ("project_id", "principal_id", "tenant_id", "created_at"):
        assert store.row_from_event({**fields, missing: ""}) is None


class _Cursor:
    def __init__(self, log: List[Tuple[str, Any]]) -> None:
        self.log = log
        self.rowcount = 2

    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def executemany(self, sql: str, rows: List[Dict[str, Any]]) -> None:
        self.log.append(("upsert", [r["command_id"] for r in rows]))

    def execute(self, sql: str, params: Any = None) -> None:
        if sql == store.REDACT_SQL:
            self.log.append(("redact", params["principal_id"]))
        elif sql == store.FILL_ROOTS_SQL:
            self.log.append(("fill_roots", None))
        else:
            self.log.append(("other", sql))


class _Conn:
    def __init__(self) -> None:
        self.log: List[Tuple[str, Any]] = []

    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield

    def cursor(self) -> _Cursor:
        return _Cursor(self.log)


def _upsert(command_id: str) -> Dict[str, Any]:
    fields = ev.dispatched_event({"command_id": command_id, "command_type": "core.tool_execution",
                                  "tenant_id": "acme", "principal_id": "ada", "project_id": "research",
                                  "created_at": "2026-11-30T14:59:00"}, queue_name="worker.w1")
    row = store.row_from_event(fields)
    assert row is not None
    return row


def _redaction(principal_id: str = "ada") -> Dict[str, Any]:
    row = store.row_from_event({"kind": ev.KIND_REDACT_PRINCIPAL, "tenant_id": "acme", "project_id": "research",
                                "principal_id": principal_id, "created_at": "2026-11-30T15:00:00"})
    assert row is not None
    return row


def test_a_redaction_applies_where_it_stands_in_the_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    partitions: List[Any] = []
    monkeypatch.setattr(store, "ensure_partitions", lambda conn, moments: partitions.append(list(moments)) or [])
    conn = _Conn()
    rows = [_upsert("c-1"), _upsert("c-2"), _redaction(), _upsert("c-3")]
    assert store.write_rows(conn, rows) == 4
    assert conn.log == [("upsert", ["c-1", "c-2"]), ("redact", "ada"), ("upsert", ["c-3"]), ("fill_roots", None)]
    assert len(partitions) == 1 and len(partitions[0]) == 3  # the upserts' months only


def test_a_batch_of_redactions_alone_touches_no_partition_and_fills_no_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "ensure_partitions", lambda *_a: pytest.fail("no partition for a redaction"))
    conn = _Conn()
    assert store.write_rows(conn, [_redaction("ada"), _redaction("bo")]) == 2
    assert conn.log == [("redact", "ada"), ("redact", "bo")]


def test_the_redaction_sql_reaches_only_the_project_and_rows_written_before_it() -> None:
    sql = " ".join(store.REDACT_SQL.split())
    assert "WHERE tenant_id = %(tenant_id)s AND project_id = %(project_id)s AND created_at <= %(before)s" in sql
    assert "principal_id = CASE WHEN principal_id = %(principal_id)s THEN %(redacted)s" in sql
    assert "subject_id = CASE WHEN subject_id = %(principal_id)s THEN %(redacted)s" in sql
    assert "'person:' || %(redacted)s" in sql
    # A later event for a redacted command keeps the stand-in: the upsert never replaces a stored id.
    upsert = " ".join(store.UPSERT_SQL.split())
    assert "principal_id = COALESCE(t.principal_id, EXCLUDED.principal_id)" in upsert
    assert "subject_id = COALESCE(t.subject_id, EXCLUDED.subject_id)" in upsert
