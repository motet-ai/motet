"""
Motet - Cost usage record: model calls in Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    The record of spend: ``audit.model_usage``, one row per model call,
    with whose key paid (``key_source``), its cost and what to bill
    (``billed_usd``); a call with no price has a null cost (unknown, not
    free). Written by the platform worker's ingest from each tenant's cost
    stream (``{tenant}:cost:model_usage:{tenant}``) and read for the cost
    API's summaries, per-person spend over a range of days, events and
    conversation totals and for rebuilding a tenant's budget counters. Rows are keyed by the call's time, tenant and
    stream entry id, so an entry read twice is written once. The usage
    summary adds the period's seat time (``seat_usage_record``).

Dependencies:
    - psycopg: the audit database connection (ingest, read)
    - motet.core.audit.store: partition month arithmetic and ``parse_created_at``

Usage:
    from motet.core.cost.usage_record import row_from_cost_event, write_usage_rows, daily_totals
    rows = [row_from_cost_event(entry_id, fields) for entry_id, fields in entries]
    write_usage_rows(conn, [r for r in rows if r])
    totals = daily_totals(conn, "acme", day)

Notes:
    - Every query filters on its tenant; under the API's reader role,
      row-level security enforces the same scope.
    - ``read_connection`` opens the API's read login under the reader (or
      admin) role, or the platform worker's ingest login, whichever this
      process holds.
    - Summaries split spend by key source (``cost_tenant_usd``,
      ``cost_platform_usd``, ``requests_tenant`` …), carry ``billed_usd``
      beside the cost, and count calls without a price
      (``unpriced_requests``).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from motet.core.audit.store import ensure_partitions, month_start, months_ready, parse_created_at
from motet.core.utils.env import parse_flag

TABLE = "audit.model_usage"
PARENT = "model_usage"
COST_STREAM_FAMILY = "cost:model_usage"

_TEXT = ("principal_id", "conversation_id", "root_conversation_id", "command_id", "task_id", "provider", "model",
         "adapter", "inference_backend", "builtin_tools")
_INTS = ("prompt_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "reasoning_tokens",
         "total_tokens", "tool_time_ms")
_MONEY = ("cost_usd", "full_cost_usd", "cache_savings_usd", "billed_usd")
COLUMNS = ("created_at", "tenant_id", "event_id") + _TEXT + _INTS + _MONEY + ("key_source", "tools_enabled")

# Whose provider key paid for a call.
KEY_SOURCES = ("principal", "tenant", "platform")

INSERT_SQL = (
    f"INSERT INTO {TABLE} ({', '.join(COLUMNS)}) VALUES ({', '.join('%(' + c + ')s' for c in COLUMNS)}) "
    "ON CONFLICT DO NOTHING"
)


def cost_stream_logical(tenant_id: str) -> str:
    """The logical key of ``tenant_id``'s cost stream (prefixed with the tenant by ``tenant_key``)."""
    return f"{COST_STREAM_FAMILY}:{tenant_id}"


def _blank(value: Any) -> Optional[str]:
    text = "" if value is None else str(value).strip()
    return text or None


def _int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _money(value: Any) -> Optional[Decimal]:
    """An amount, or None when the entry has none (an unpriced call)."""
    text = "" if value is None else str(value).strip()
    if not text or text.lower() == "none":
        return None
    try:
        return Decimal(text)
    except Exception:
        return None


def _key_source(value: Any) -> str:
    text = ("" if value is None else str(value)).strip().lower()
    return text if text in KEY_SOURCES else "platform"


def row_from_cost_event(entry_id: str, fields: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """One row from a cost stream entry; None when it has no time or tenant."""
    created_at = parse_created_at(fields.get("timestamp"))
    tenant_id = _blank(fields.get("tenant_id"))
    if created_at is None or tenant_id is None:
        return None
    row: Dict[str, Any] = {"created_at": created_at, "tenant_id": tenant_id, "event_id": entry_id}
    row.update({name: _blank(fields.get(name)) for name in _TEXT})
    row.update({name: _int(fields.get(name)) for name in _INTS})
    row.update({name: _money(fields.get(name)) for name in _MONEY})
    row["key_source"] = _key_source(fields.get("key_source"))
    row["tools_enabled"] = parse_flag(fields.get("tools_enabled"))
    return row


def write_usage_rows(conn: Any, rows: Sequence[Dict[str, Any]]) -> int:
    """Insert rows (an entry already written is skipped) in one transaction; the number given."""
    if not rows:
        return 0
    with months_ready((r["created_at"] for r in rows), parent=PARENT) as asks, conn.transaction():
        if asks:
            ensure_partitions(conn, (r["created_at"] for r in rows), parent=PARENT)
        with conn.cursor() as cur:
            cur.executemany(INSERT_SQL, list(rows))
    return len(rows)


# --- reads ---


def cost_read_url() -> Tuple[str, bool]:
    """(URL, whether it is the API's read login): the API's audit read URL, else the platform worker's ingest URL."""
    from motet.core.audit.ingest import audit_database_url
    from motet.core.audit.reader import read_database_url

    read = read_database_url()
    return (read, True) if read else (audit_database_url(), False)


@contextmanager
def read_connection(tenant_id: Optional[str], *, admin: bool = False) -> Iterator[Any]:
    """A cursor that reads ``tenant_id``'s rows (every tenant's for ``admin``), in one transaction."""
    from motet.core.audit.reader import scoped_cursor

    url, reader = cost_read_url()
    if not url:
        raise RuntimeError("no cost read database URL on this process "
                           "(MOTET_AUDIT_READ_DATABASE_URL, or the platform worker's audit URL)")
    with scoped_cursor(url, tenant_id, admin=admin, switch_role=reader) as cur:
        yield cur


def day_bounds(date_key: str) -> Tuple[datetime, datetime]:
    """[start, end) of a UTC day given as YYYY-MM-DD."""
    start = datetime.strptime(date_key, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return start, start + timedelta(days=1)


_TOTALS = (
    "coalesce(sum(cost_usd), 0), count(*), coalesce(sum(prompt_tokens), 0), coalesce(sum(output_tokens), 0), "
    "coalesce(sum(cache_read_tokens), 0), coalesce(sum(cache_creation_tokens), 0), "
    "coalesce(sum(reasoning_tokens), 0), coalesce(sum(total_tokens), 0), coalesce(sum(cache_savings_usd), 0)"
)

# Per key source: cost, billed, requests, unpriced requests.
_BY_SOURCE = (
    "key_source, coalesce(sum(cost_usd), 0), coalesce(sum(billed_usd), 0), count(*), "
    "count(*) FILTER (WHERE cost_usd IS NULL)"
)


def _source_split(cur: Any, tenant_id: str, since: datetime, end: datetime) -> Dict[str, Any]:
    """Spend split by whose key paid, the billed total, and how many calls had no price."""
    cur.execute(
        f"SELECT {_BY_SOURCE} FROM {TABLE} WHERE tenant_id = %s AND created_at >= %s AND created_at < %s "
        "GROUP BY key_source",
        (tenant_id, since, end),
    )
    out: Dict[str, Any] = {"billed_usd": 0.0, "unpriced_requests": 0}
    for source in KEY_SOURCES:
        out[f"cost_{source}_usd"] = 0.0
        out[f"requests_{source}"] = 0
    for source, cost, billed, requests, unpriced in cur.fetchall():
        source = _key_source(source)
        out[f"cost_{source}_usd"] += float(cost)
        out[f"requests_{source}"] += int(requests)
        out["billed_usd"] += float(billed)
        out["unpriced_requests"] += int(unpriced)
    return out


def daily_totals(cur: Any, tenant_id: str, date_key: str) -> Dict[str, Any]:
    """The day's spend for a tenant, as the cost summary reports it."""
    start, end = day_bounds(date_key)
    cur.execute(f"SELECT {_TOTALS} FROM {TABLE} WHERE tenant_id = %s AND created_at >= %s AND created_at < %s",
                (tenant_id, start, end))
    cost, requests, prompt, output, cache_read, cache_creation, reasoning, total, savings = cur.fetchone()
    return {
        "tenant_id": tenant_id,
        "date": date_key,
        "total_cost_usd": float(cost),
        "model_costs_usd": float(cost),
        "total_requests": int(requests),
        "total_prompt_tokens": int(prompt),
        "total_output_tokens": int(output),
        "total_cache_read_tokens": int(cache_read),
        "total_cache_creation_tokens": int(cache_creation),
        "total_reasoning_tokens": int(reasoning),
        "total_tokens": int(total),
        "cache_savings_usd": float(savings),
        **_source_split(cur, tenant_id, start, end),
    }


def usage_summary(cur: Any, tenant_id: str, date_key: str) -> Dict[str, Any]:
    """A day's spend, requests, tokens, seat time and held workspace storage, and its month's up to the end of that day."""
    from motet.core.cost.seat_usage_record import seat_totals
    from motet.core.cost.workspace_storage_record import storage_gib_days

    start, end = day_bounds(date_key)
    out: Dict[str, Any] = {"tenant_id": tenant_id, "date": date_key}
    for period, since in (("daily", start), ("monthly", month_start(start))):
        cur.execute(
            f"SELECT coalesce(sum(cost_usd), 0), count(*), coalesce(sum(total_tokens), 0) FROM {TABLE} "
            "WHERE tenant_id = %s AND created_at >= %s AND created_at < %s",
            (tenant_id, since, end),
        )
        cost, requests, tokens = cur.fetchone()
        out[period] = {"cost_usd": float(cost), "requests": int(requests), "tokens": int(tokens),
                       **_source_split(cur, tenant_id, since, end),
                       **seat_totals(cur, [tenant_id], since, end),
                       "workspace_gib_days": storage_gib_days(cur, [tenant_id], since.date(), end.date())}
    return out


def daily_by_principal(cur: Any, tenant_id: str, date_key: str) -> Dict[str, float]:
    """The day's spend per principal (``anonymous`` for calls without one); 0 when none of their calls has a price."""
    start, end = day_bounds(date_key)
    cur.execute(
        f"SELECT coalesce(principal_id, 'anonymous'), coalesce(sum(cost_usd), 0) FROM {TABLE} "
        "WHERE tenant_id = %s AND created_at >= %s AND created_at < %s GROUP BY 1 ORDER BY 1",
        (tenant_id, start, end),
    )
    return {str(principal): float(cost) for principal, cost in cur.fetchall()}


_PERSON = "coalesce(principal_id, 'anonymous')"


def _people_filter(tenant_id: str, start: datetime, end: datetime, provider: Optional[str],
                   principal_id: Optional[str]) -> Tuple[str, List[Any]]:
    """The WHERE clause and its values for a tenant's calls in [start, end), narrowed to a provider or a person."""
    clause, params = "tenant_id = %s AND created_at >= %s AND created_at < %s", [tenant_id, start, end]
    if principal_id:
        clause += f" AND {_PERSON} = %s"
        params.append(principal_id)
    if provider:
        # A provider's people are idp:{provider}:{subject}; a provider id holds no LIKE wildcard.
        clause += " AND principal_id LIKE %s"
        params.append(f"idp:{provider}:%")
    return clause, params


def people_spend(cur: Any, tenant_id: str, start: datetime, end: datetime, *, provider: Optional[str] = None,
                 principal_id: Optional[str] = None, after: Optional[str] = None,
                 limit: int = 100) -> List[Dict[str, Any]]:
    """Spend, calls and tokens per person for calls in [start, end), by person id, after ``after`` when given.

    ``anonymous`` stands for calls without a person. ``cost_usd`` sums the priced calls;
    ``unpriced_requests`` counts the rest.
    """
    clause, params = _people_filter(tenant_id, start, end, provider, principal_id)
    if after is not None:
        clause += f" AND {_PERSON} > %s"
        params.append(after)
    cur.execute(
        f"SELECT {_PERSON}, coalesce(sum(cost_usd), 0), count(*), count(*) FILTER (WHERE cost_usd IS NULL), "
        f"coalesce(sum(total_tokens), 0) FROM {TABLE} WHERE {clause} GROUP BY 1 ORDER BY 1 LIMIT %s",
        params + [max(1, int(limit))],
    )
    return [{"principal_id": str(person), "cost_usd": float(cost), "requests": int(requests),
             "unpriced_requests": int(unpriced), "total_tokens": int(tokens)}
            for person, cost, requests, unpriced, tokens in cur.fetchall()]


def people_spend_totals(cur: Any, tenant_id: str, start: datetime, end: datetime, *, provider: Optional[str] = None,
                        principal_id: Optional[str] = None) -> Dict[str, Any]:
    """The same calls summed over everyone: people, cost, calls and tokens."""
    clause, params = _people_filter(tenant_id, start, end, provider, principal_id)
    cur.execute(
        f"SELECT count(DISTINCT {_PERSON}), coalesce(sum(cost_usd), 0), count(*), coalesce(sum(total_tokens), 0) "
        f"FROM {TABLE} WHERE {clause}", params)
    people, cost, requests, tokens = cur.fetchone()
    return {"people": int(people), "cost_usd": float(cost), "requests": int(requests), "total_tokens": int(tokens)}


EVENT_COLUMNS = ("event_id", "created_at") + _TEXT + _INTS + _MONEY + ("key_source", "tools_enabled")


def recent_events(cur: Any, tenant_id: str, *, count: int, before: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """The tenant's newest calls first, older than ``before`` when given."""
    clause, params = ("AND created_at < %s", [tenant_id, before]) if before else ("", [tenant_id])
    cur.execute(
        f"SELECT {', '.join(EVENT_COLUMNS)} FROM {TABLE} WHERE tenant_id = %s {clause} "
        "ORDER BY created_at DESC, event_id DESC LIMIT %s",
        params + [max(1, int(count))],
    )
    events = []
    for values in cur.fetchall():
        event = dict(zip(EVENT_COLUMNS, values))
        event["timestamp"] = event.pop("created_at").astimezone(timezone.utc).isoformat()
        events.append({k: (float(v) if isinstance(v, Decimal) else v) for k, v in event.items()})
    return events


def conversation_rows(cur: Any, tenant_id: str, conversation_id: str, *, include_children: bool) -> List[Dict[str, Any]]:
    """The calls of a conversation (and, with children, of every conversation whose root it is)."""
    where = "conversation_id = %s" + (" OR root_conversation_id = %s" if include_children else "")
    params = [tenant_id, conversation_id] + ([conversation_id] if include_children else [])
    cur.execute(
        f"SELECT event_id, conversation_id, provider, model, cost_usd, full_cost_usd, prompt_tokens, output_tokens, "
        f"total_tokens, key_source, billed_usd FROM {TABLE} WHERE tenant_id = %s AND ({where})",
        params,
    )
    names = ("event_id", "conversation_id", "provider", "model", "cost_usd", "full_cost_usd", "prompt_tokens",
             "output_tokens", "total_tokens", "key_source", "billed_usd")
    return [dict(zip(names, values)) for values in cur.fetchall()]


def budget_sums(cur: Any, tenant_id: str, now: datetime) -> Dict[str, Any]:
    """Today's and this month's spend, requests and tokens, in total and per principal: the budget counters."""
    day = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    month = month_start(now)
    out: Dict[str, Any] = {}
    for period, since in (("daily", day), ("monthly", month)):
        cur.execute(
            f"SELECT coalesce(principal_id, 'anonymous'), coalesce(sum(cost_usd), 0), count(*), "
            f"coalesce(sum(total_tokens), 0) FROM {TABLE} WHERE tenant_id = %s AND created_at >= %s GROUP BY 1",
            (tenant_id, since),
        )
        by_principal: Dict[str, float] = {}
        cost = Decimal(0)
        requests = tokens = 0
        for principal, spent, count, used in cur.fetchall():
            by_principal[str(principal)] = float(spent)
            cost += spent
            requests += int(count)
            tokens += int(used)
        out[period] = {"cost_usd": float(cost), "requests": requests, "tokens": tokens, "by_principal": by_principal}
    return out


def platform_key_spend(cur: Any, tenant_id: str, since: Optional[datetime]) -> float:
    """Spend the platform's keys paid for ``tenant_id`` since ``since`` (all time when None): the allowance counter."""
    clause, params = ("AND created_at >= %s", [tenant_id, since]) if since else ("", [tenant_id])
    cur.execute(f"SELECT coalesce(sum(cost_usd), 0) FROM {TABLE} WHERE tenant_id = %s AND key_source = 'platform' "
                f"{clause}", params)
    return float(cur.fetchone()[0])


def pending_conversation_rows(redis: Any, tenant_id: str, conversation_id: str, *, include_children: bool,
                              recorded: Iterable[str]) -> List[Dict[str, Any]]:
    """Calls of the conversation still in the tenant's cost stream (not yet ingested), minus ``recorded`` ids."""
    from motet.core.distributed.tenant_keys import tenant_key
    from motet.core.utils.redis_decode import redis_text

    seen = set(recorded)
    rows: List[Dict[str, Any]] = []
    for entry_id, fields in redis.xrange(tenant_key(tenant_id, cost_stream_logical(tenant_id))) or []:
        entry = redis_text(entry_id)
        data = {redis_text(k): redis_text(v) for k, v in (fields or {}).items()}
        cid = data.get("conversation_id") or ""
        root = data.get("root_conversation_id") or ""
        if entry in seen or not (cid == conversation_id or (include_children and root == conversation_id)):
            continue
        row = row_from_cost_event(entry, data)
        if row is not None:
            rows.append(row)
    return rows


__all__ = [
    "COLUMNS", "COST_STREAM_FAMILY", "KEY_SOURCES", "PARENT", "TABLE", "budget_sums", "conversation_rows", "cost_stream_logical",
    "cost_read_url", "daily_by_principal", "platform_key_spend", "daily_totals", "day_bounds", "pending_conversation_rows",
    "people_spend", "people_spend_totals",
    "read_connection", "recent_events", "row_from_cost_event", "usage_summary", "write_usage_rows",
]
