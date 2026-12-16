"""
Motet - Test fixture: records.kv as a psycopg connection over the change stream

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    ``RecordsKV`` holds what the ingest would hold in ``records.kv`` after
    draining a tenant's change stream from a ``MemoryRedis`` (``ingest``),
    and answers, through ``cursor()``, the queries the change log's rebuild
    and the shelved conversations' platform side make, in the shape
    Postgres answers them (jsonb as Python values, bytea as bytes, a
    ``vector_send(embedding)`` in pgvector's binary form, a nearest-vector
    ranking by cosine distance). A query it does not know raises, so a new
    query gets an answer here or a test fails.

Dependencies:
    - motet.core.records.change_log: ``row_from_change`` (the ingest's row)
    - tests.fixtures.memory_redis: the stream

Usage:
    record = RecordsKV()
    record.ingest(redis, "acme")
    change_log.rebuild_tenant(redis, record, "acme")

Notes:
    - ``DELETE ... key = ANY`` removes rows as a platform pass would; the
      next ``ingest`` reads only entries after those it has read.
"""

from __future__ import annotations

import base64
import json
import math
import struct
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

from motet.core.records import change_log


class RecordsKV:
    """``records.kv`` of the tenants ingested, keyed (tenant, key, member)."""

    def __init__(self) -> None:
        self.rows: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self._read: Dict[str, str] = {}
        self.queries: List[str] = []

    def ingest(self, redis: Any, tenant_id: str) -> int:
        """Write the stream's entries since the last ingest (per key the newest wins); how many were read."""
        start = self._read.get(tenant_id)
        seen = _version(start) if start else (-1, -1)
        entries = [(i, f) for i, f in redis.xrange(change_log.stream_key(tenant_id)) if _version(i) > seen]
        for entry_id, fields in entries:
            row = change_log.row_from_change(entry_id, fields)
            self._read[tenant_id] = entry_id
            if row is None:
                continue
            ident = (row["tenant_id"], row["key"], row["member"])
            held = self.rows.get(ident)
            if held is None or (held["version_ms"], held["version_seq"]) < (row["version_ms"], row["version_seq"]):
                self.rows[ident] = row
        return len(entries)

    def live(self, tenant_id: str) -> List[Dict[str, Any]]:
        now = datetime.now(timezone.utc)
        return [r for (t, _k, _m), r in sorted(self.rows.items()) if t == tenant_id and not r["deleted"]
                and (r["expires_at"] is None or r["expires_at"] > now)]

    def autocommit(self) -> "RecordsKV":
        return self

    def __enter__(self) -> "RecordsKV":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield

    @contextmanager
    def cursor(self, name: str = "") -> Iterator["_Cursor"]:
        yield _Cursor(self)


def _version(entry_id: str) -> Tuple[int, int]:
    ms, _, seq = str(entry_id).partition("-")
    return int(ms), int(seq or 0)


def _value(row: Dict[str, Any]) -> Any:
    return None if row["value"] is None else json.loads(row["value"])


def _text(row: Dict[str, Any], name: str) -> Optional[str]:
    """A logged hash field as text, decoding it when ``b64`` names it (what the SQL's CASE does)."""
    raw = (_value(row) or {}).get(name)
    if raw is None:
        return None
    if name in str(row.get("b64") or "").split(","):
        return base64.b64decode(raw).decode("utf-8")
    return str(raw)


def _field(row: Dict[str, Any], name: str) -> Optional[float]:
    raw = _text(row, name)
    return None if raw is None else float(raw)


def _sent(raw: Optional[bytes]) -> Optional[bytes]:
    """``vector_send``: a 16-bit length, 16 unused bits, big-endian float32 values."""
    if raw is None:
        return None
    values = struct.unpack(f"<{len(raw) // 4}f", raw)
    return struct.pack(f">HH{len(values)}f", len(values), 0, *values)


def _floats(literal: str) -> List[float]:
    return [float(v) for v in literal.strip("[]").split(",") if v]


def _distance(raw: bytes, query: List[float]) -> float:
    """pgvector's ``<=>``: cosine distance, NaN for a zero vector."""
    values = struct.unpack(f"<{len(raw) // 4}f", raw)
    dot = sum(a * b for a, b in zip(values, query))
    norm = math.sqrt(sum(a * a for a in values)) * math.sqrt(sum(b * b for b in query))
    return 1.0 - dot / norm if norm else math.nan


def _comparable(row: Dict[str, Any], dims: int) -> bool:
    raw = row.get("embedding")
    return raw is not None and len(raw) // 4 == dims


def _indexes(row: Dict[str, Any]) -> Any:
    return json.loads(row["indexes"]) if row.get("indexes") else None


class _Cursor:
    def __init__(self, record: RecordsKV) -> None:
        self.record = record
        self._pending: List[tuple] = []
        self.rowcount = 0

    def execute(self, sql: str, params: Any = None) -> None:  # noqa: C901 - one branch per query the code makes
        record, flat = self.record, " ".join(sql.split())
        record.queries.append(flat)
        if isinstance(params, dict):
            self._named(flat, params)
            return
        params = tuple(params or ())
        tenant = params[0] if params else ""
        live = record.live(tenant) if tenant else []
        if flat.startswith("DELETE FROM records.kv WHERE tenant_id = %s AND key = ANY(%s)"):
            doomed = set(params[1])
            for ident in [i for i in record.rows if i[0] == tenant and i[1] in doomed]:
                del record.rows[ident]
                self.rowcount += 1
            self._pending = []
        elif "max(sequence)" in flat:
            top: Dict[str, int] = {}
            for r in live:
                if r["conversation_id"] and r["sequence"] is not None:
                    top[r["conversation_id"]] = max(top.get(r["conversation_id"], 0), r["sequence"])
            self._pending = list(top.items())
        elif "version_ms DESC" in flat:
            versions = [(r["version_ms"], r["version_seq"]) for (t, _k, _m), r in record.rows.items() if t == tenant]
            self._pending = [max(versions)] if versions else []
        elif flat.startswith("SELECT key FROM records.kv") and "starts_with(key, %s)" in flat:
            self._pending = [(r["key"],) for r in live if r["family"] == "conversation" and r["kind"] == "string"
                             and r["key"].startswith(params[1])]
        elif flat.startswith("SELECT conversation_id, key, family, indexes, CASE"):
            cids = set(params[1])
            self._pending = [
                (r["conversation_id"], r["key"], r["family"], _indexes(r),
                 {"memory_type": (_value(r) or {}).get("memory_type")} if r["family"] == "vector" else None, r["b64"])
                for r in live if r["conversation_id"] in cids and r["kind"] == "hash"
                and r["family"] in ("memory", "vector")]
        elif flat.startswith("SELECT key, value, b64, indexes, vector_send(embedding) FROM records.kv"):
            keys = set(params[1])
            self._pending = [(r["key"], _value(r), r["b64"], _indexes(r), _sent(r.get("embedding")))
                             for r in live if r["key"] in keys and r["member"] == ""]
        elif flat.startswith("SELECT key, member, kind, value, b64, indexes, expires_at, family, vector_send(embedding)"):
            rows = live if len(params) == 1 else [r for r in live if r["conversation_id"] == params[1]]
            self._pending = [(r["key"], r["member"], r["kind"], _value(r), r["b64"], _indexes(r), r["expires_at"],
                              r["family"], _sent(r.get("embedding")))
                             for r in sorted(rows, key=lambda r: (r["key"], r["member"]))]
        elif flat.startswith("SELECT key, value, b64 FROM records.kv") and "sequence IS NOT NULL" in flat:
            _t, cid, prefix, before, _before, limit = params
            rows = [r for r in live if r["conversation_id"] == cid and r["family"] == "memory" and r["kind"] == "hash"
                    and r["sequence"] is not None and r["key"].startswith(prefix)
                    and (before is None or r["sequence"] < before)]
            rows.sort(key=lambda r: -r["sequence"])
            self._pending = [(r["key"], _value(r), r["b64"]) for r in rows[:limit]]
        elif flat.startswith("SELECT key, member, value FROM records.kv"):
            self._pending = [(r["key"], r["member"], _value(r)) for r in live
                             if r["family"] == "conversation" and r["kind"] == "field" and r["key"].startswith("conv:")]
        elif flat.startswith("SELECT 1 FROM records.kv WHERE tenant_id = %s AND key = %s"):
            self._pending = [(1,)] if any(r["key"] == params[1] for r in live) else []
        else:
            raise AssertionError(f"records.kv fixture has no answer for: {flat}")

    def _named(self, flat: str, params: Dict[str, Any]) -> None:
        """The nearest-vector queries, which name their parameters."""
        live = self.record.live(params["tenant"])
        query, dims = _floats(params["query"]), params["dims"]
        rows = [r for r in live if r["conversation_id"] in set(params["conversations"]) and r["family"] == "vector"
                and r["kind"] == "hash" and _text(r, "memory_type") == params["type"]]
        if flat.startswith("SELECT key, similarity FROM (SELECT key, 1 - (embedding <=>"):
            ranked: Dict[str, List[Tuple[float, str]]] = {}
            for r in rows:
                if _comparable(r, dims) and _text(r, "project_id") == params["project"]:
                    ranked.setdefault(r["conversation_id"], []).append((_distance(r["embedding"], query), r["key"]))
            self._pending = [(key, 1.0 - distance) for found in ranked.values()
                             for distance, key in sorted(found, key=_nan_last)[:params["per"]]]
        elif flat.startswith("WITH newest AS (SELECT key, embedding, ok, row_number()"):
            at_from, at_to, cap = params["at_from"], params["at_to"], params["cap"]
            timed = [(_field(r, "at"), r) for r in rows if _text(r, "principal_id") == params["principal"]]
            timed = [(at, r) for at, r in timed if (at_from is None or (at is not None and at >= at_from))
                     and (at_to is None or (at is not None and at < at_to))]
            timed.sort(key=lambda pair: (-(pair[0] or 0.0), pair[1]["key"]))
            newest = [r for _at, r in timed[:cap]]
            ok = [r for r in newest if _comparable(r, dims) and _text(r, "project_id") == params["project"]
                  and _text(r, "vt") == params["vt"]]
            best = sorted(((_distance(r["embedding"], query), r["key"]) for r in ok), key=_nan_last)[:params["limit"]]
            counts = (len(ok), len(newest) - len(ok), len(timed) > cap)
            self._pending = [counts + (key, 1.0 - distance) for distance, key in best] or [counts + (None, None)]
        else:
            raise AssertionError(f"records.kv fixture has no answer for: {flat}")

    def fetchall(self) -> List[tuple]:
        out, self._pending = self._pending, []
        return out

    def fetchmany(self, n: int) -> List[tuple]:
        out, self._pending = self._pending[:n], self._pending[n:]
        return out

    def fetchone(self) -> Optional[tuple]:
        return self._pending.pop(0) if self._pending else None


def _nan_last(pair: Tuple[float, str]) -> Tuple[bool, float, str]:
    """Postgres orders NaN after every number."""
    return (math.isnan(pair[0]), 0.0 if math.isnan(pair[0]) else pair[0], pair[1])


def stamp(seconds_ago: float) -> float:
    """A wall-clock time ``seconds_ago`` before now."""
    return time.time() - seconds_ago


__all__ = ["RecordsKV", "stamp"]
