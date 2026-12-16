"""
Motet - Command audit store: one Postgres row per command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    Folds audit events into ``audit.command_events``: one row per command,
    keyed by (``created_at``, ``tenant_id``, ``command_id``), in monthly
    range partitions on ``created_at``. The tenant is part of the key, so
    an event can only ever touch a row of the tenant whose stream it came
    from. Each event is an upsert that merges instead of
    overwriting: the earliest dispatch and start times win, the latest
    finish time wins, the status only moves forward through
    dispatched < started < suspended < a final status (a later final
    status replaces an earlier one), the resume epoch only grows, and
    ``recorded_by`` collects which sides reported. A child's root command
    is filled in from its parent's row after each batch.

    A redaction event (``events.redact_principal``) is applied where it
    stands in the batch: on the tenant's rows in its project written at or
    before it, the person's id becomes its redacted stand-in wherever it is
    the actor (``principal_id``) or the subject (``subject_id``, and an
    ``item_ref`` of ``person:<id>``). The upsert keeps an existing
    ``principal_id`` and ``subject_id``, so a later event for a redacted
    command never brings the id back.

    The schema, roles and row-level security are created by the Alembic
    migrations (``motet.core.audit.migrations``); this module only writes
    rows and makes sure the partitions a batch needs exist (through
    ``audit.ensure_month_partition_of``, so the ingest login need not own the
    table). A month's partition is asked for once in a process
    (``months_ready``, around each write's transaction): the first write of
    a month asks and, once it has committed, the month is remembered; until
    then it is the process's only writer of a new month. A write that fails
    forgets every month (``forget_partitions``), and so does the retention
    pass after it drops a partition, so the next write asks again.

Dependencies:
    - psycopg: the connection the ingest consumer passes in
    - motet.core.audit.events: the status names, the redaction event and its stand-in
    - motet.core.workers.concurrency_primitives: ``WorkerLock`` (one writer of a new month at a time)

Usage:
    from motet.core.audit.store import row_from_event, write_rows
    rows = [row_from_event(fields) for fields in events]
    write_rows(conn, [r for r in rows if r is not None])

Notes:
    - Events arrive in stream order per tenant; one statement per event
      (``executemany``) keeps several events for one command in one batch
      correct, which a multi-row ``ON CONFLICT`` insert would reject.
    - A row whose ``created_at`` cannot be read is dropped (logged): it
      could not be matched with the command's other events.
    - Two platform members that write a month's first rows at once can
      still make its partition at once; Postgres refuses the second, whose
      batch stays pending and is written on its next pass.
"""

from __future__ import annotations

import itertools
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

import structlog

from motet.core.audit.events import (
    KIND_REDACT_PRINCIPAL,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_DISPATCHED,
    STATUS_FAILED,
    STATUS_STARTED,
    STATUS_SUSPENDED,
    redacted_principal_id,
)
from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID
from motet.core.workers.concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

# Events that end a slice (the migration's audit.status_rank orders them).
_ENDING = (STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED, STATUS_SUSPENDED)

SCHEMA = "audit"
TABLE = f"{SCHEMA}.command_events"

_TEXT_COLUMNS = (
    "command_type", "task_id", "root_command_id", "parent_command_id", "conversation_id",
    "tenant_id", "principal_id", "project_id", "worker_id", "agent_id", "model_provider", "model_name",
    "error_class", "grant_jti", "detail", "tool_name", "workflow_id",
    "subject_id", "access_basis", "grant_id", "item_ref",
)

UPSERT_SQL = f"""
INSERT INTO {TABLE} AS t (
    created_at, command_id, command_type, task_id, root_command_id, parent_command_id,
    conversation_id, tenant_id, principal_id, project_id, worker_id, agent_id, model_provider,
    model_name, dispatched_at, started_at, finished_at, duration_ms, status, resume_epoch,
    error_class, grant_jti, detail, recorded_by, tool_name, workflow_id, loop_iteration,
    subject_id, access_basis, grant_id, item_ref
) VALUES (
    %(created_at)s, %(command_id)s, %(command_type)s, %(task_id)s, %(root_command_id)s,
    %(parent_command_id)s, %(conversation_id)s, %(tenant_id)s, %(principal_id)s, %(project_id)s,
    %(worker_id)s, %(agent_id)s, %(model_provider)s, %(model_name)s, %(dispatched_at)s,
    %(started_at)s, %(finished_at)s, %(duration_ms)s, %(status)s, %(resume_epoch)s,
    %(error_class)s, %(grant_jti)s, %(detail)s, %(recorded_by)s, %(tool_name)s, %(workflow_id)s,
    %(loop_iteration)s, %(subject_id)s, %(access_basis)s, %(grant_id)s, %(item_ref)s
)
ON CONFLICT (created_at, tenant_id, command_id) DO UPDATE SET
    command_type = COALESCE(t.command_type, EXCLUDED.command_type),
    task_id = COALESCE(t.task_id, EXCLUDED.task_id),
    root_command_id = COALESCE(t.root_command_id, EXCLUDED.root_command_id),
    parent_command_id = COALESCE(t.parent_command_id, EXCLUDED.parent_command_id),
    conversation_id = COALESCE(t.conversation_id, EXCLUDED.conversation_id),
    principal_id = COALESCE(t.principal_id, EXCLUDED.principal_id),
    project_id = COALESCE(t.project_id, EXCLUDED.project_id),
    worker_id = CASE WHEN 'execute' = ANY(EXCLUDED.recorded_by)
                     THEN COALESCE(EXCLUDED.worker_id, t.worker_id)
                     ELSE COALESCE(t.worker_id, EXCLUDED.worker_id) END,
    agent_id = COALESCE(t.agent_id, EXCLUDED.agent_id),
    model_provider = COALESCE(t.model_provider, EXCLUDED.model_provider),
    model_name = COALESCE(t.model_name, EXCLUDED.model_name),
    dispatched_at = LEAST(t.dispatched_at, EXCLUDED.dispatched_at),
    started_at = LEAST(t.started_at, EXCLUDED.started_at),
    finished_at = GREATEST(t.finished_at, EXCLUDED.finished_at),
    duration_ms = COALESCE(EXCLUDED.duration_ms, t.duration_ms),
    status = CASE WHEN {SCHEMA}.status_rank(EXCLUDED.status) >= {SCHEMA}.status_rank(t.status)
                  THEN EXCLUDED.status ELSE t.status END,
    resume_epoch = GREATEST(t.resume_epoch, EXCLUDED.resume_epoch),
    error_class = COALESCE(EXCLUDED.error_class, t.error_class),
    grant_jti = COALESCE(EXCLUDED.grant_jti, t.grant_jti),
    detail = COALESCE(t.detail, EXCLUDED.detail),
    tool_name = COALESCE(t.tool_name, EXCLUDED.tool_name),
    workflow_id = COALESCE(t.workflow_id, EXCLUDED.workflow_id),
    loop_iteration = COALESCE(t.loop_iteration, EXCLUDED.loop_iteration),
    subject_id = COALESCE(t.subject_id, EXCLUDED.subject_id),
    access_basis = COALESCE(t.access_basis, EXCLUDED.access_basis),
    grant_id = COALESCE(t.grant_id, EXCLUDED.grant_id),
    item_ref = COALESCE(t.item_ref, EXCLUDED.item_ref),
    recorded_by = ARRAY(SELECT DISTINCT unnest(t.recorded_by || EXCLUDED.recorded_by) ORDER BY 1),
    ingested_at = now()
"""

#: A redaction row's marker; every other row is an upsert's parameters.
REDACT = "redact"

REDACT_SQL = f"""
UPDATE {TABLE} SET
    principal_id = CASE WHEN principal_id = %(principal_id)s THEN %(redacted)s ELSE principal_id END,
    subject_id = CASE WHEN subject_id = %(principal_id)s THEN %(redacted)s ELSE subject_id END,
    item_ref = CASE WHEN item_ref = 'person:' || %(principal_id)s THEN 'person:' || %(redacted)s ELSE item_ref END
WHERE tenant_id = %(tenant_id)s
  AND project_id = %(project_id)s
  AND created_at <= %(before)s
  AND (principal_id = %(principal_id)s OR subject_id = %(principal_id)s)
"""

FILL_ROOTS_SQL = f"""
UPDATE {TABLE} AS c SET root_command_id = p.root_command_id
FROM {TABLE} AS p
WHERE c.root_command_id IS NULL
  AND c.command_id = ANY(%(ids)s)
  AND c.created_at >= %(since)s
  AND p.tenant_id = c.tenant_id
  AND p.command_id = c.parent_command_id
  AND p.root_command_id IS NOT NULL
"""


def _none_if_blank(value: Any) -> Optional[str]:
    text = "" if value is None else str(value).strip()
    return text or None


def parse_created_at(value: Any) -> Optional[datetime]:
    """The envelope's ``created_at`` (naive UTC isoformat) as an aware datetime; None when unreadable."""
    text = _none_if_blank(value)
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _epoch(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> Optional[int]:
    try:
        return int(float(value)) if _none_if_blank(value) is not None else None
    except (TypeError, ValueError):
        return None


def redaction_from_event(fields: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """A redaction's parameters from its stream event; None when it does not name a tenant, project and person."""
    before = parse_created_at(fields.get("created_at"))
    tenant_id = _none_if_blank(fields.get("tenant_id"))
    project_id = _none_if_blank(fields.get("project_id"))
    principal_id = _none_if_blank(fields.get("principal_id"))
    if before is None or not (tenant_id and project_id and principal_id):
        return None
    return {REDACT: True, "tenant_id": tenant_id, "project_id": project_id, "principal_id": principal_id,
            "redacted": redacted_principal_id(tenant_id, principal_id), "before": before}


def row_from_event(fields: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """One upsert's (or a redaction's) parameters from a stream event; None when it cannot be placed."""
    if fields.get("kind") == KIND_REDACT_PRINCIPAL:
        return redaction_from_event(fields)
    created_at = parse_created_at(fields.get("created_at"))
    command_id = _none_if_blank(fields.get("command_id"))
    event = str(fields.get("event") or "")
    if created_at is None or command_id is None or not event:
        return None
    at = _epoch(fields.get("at"))
    row: Dict[str, Any] = {name: _none_if_blank(fields.get(name)) for name in _TEXT_COLUMNS}
    row.update({
        "created_at": created_at,
        "command_id": command_id,
        "tenant_id": _none_if_blank(fields.get("tenant_id")) or PLATFORM_TENANT_ID,
        "dispatched_at": at if event == STATUS_DISPATCHED else None,
        "started_at": at if event == STATUS_STARTED else None,
        "finished_at": at if event in _ENDING else None,
        "duration_ms": _int(fields.get("duration_ms")),
        "status": event,
        "resume_epoch": _int(fields.get("resume_epoch")),
        "loop_iteration": _int(fields.get("loop_iteration")),
        "recorded_by": [str(fields.get("side") or "unknown")],
    })
    return row


def month_start(moment: datetime) -> datetime:
    return datetime(moment.year, moment.month, 1, tzinfo=timezone.utc)


def next_month(start: datetime) -> datetime:
    return datetime(start.year + (start.month // 12), start.month % 12 + 1, 1, tzinfo=timezone.utc)


def partition_name(start: datetime) -> str:
    return f"command_events_y{start.year:04d}m{start.month:02d}"


# The monthly partitions this process has seen exist, by (parent table, month start).
_known_months: Set[Tuple[str, datetime]] = set()
# Held by a writer whose months include one this process has not seen, until its transaction ends.
_new_month_lock = WorkerLock()


def forget_partitions() -> None:
    """Forget which partitions this process has seen exist: the next write asks for its months again."""
    _known_months.clear()


@contextmanager
def months_ready(moments: Iterable[datetime], *, parent: str = "command_events") -> Iterator[bool]:
    """Around a write's transaction: whether it must ask for its months' partitions (``ensure_partitions``).

    A month is asked for once in a process: the block that asks remembers
    its months when it ends without raising. Until then it is this
    process's only writer of a month not yet seen, because of two
    transactions that make one partition at once Postgres refuses the
    second. A block that raises forgets every month: the refusal may be a
    month whose partition is gone (the retention of a month past its age).
    """
    months = {(parent, month_start(m)) for m in moments}
    asks = not months <= _known_months
    if asks:
        _new_month_lock.acquire()
        if months <= _known_months:  # the writer this one waited for made them
            _new_month_lock.release()
            asks = False
    try:
        yield asks
        if asks:
            _known_months.update(months)
    except Exception:
        forget_partitions()
        raise
    finally:
        if asks:
            _new_month_lock.release()


def ensure_partitions(conn: Any, moments: Iterable[datetime], *, parent: str = "command_events") -> List[str]:
    """Make sure the monthly partitions of ``audit.<parent>`` these moments fall in exist; their names.

    Goes through ``audit.ensure_month_partition_of`` (SECURITY DEFINER, owned
    by the table owner), so a login that does not own the table can do it.
    """
    names: List[str] = []
    with conn.cursor() as cur:
        for start in sorted({month_start(m) for m in moments}):
            cur.execute("SELECT audit.ensure_month_partition_of(%s, %s)", (parent, start))
            names.append(cur.fetchone()[0])
    return names


def write_rows(conn: Any, rows: Sequence[Dict[str, Any]]) -> int:
    """Upsert rows and apply redactions in order, then fill children's roots from their parents; one transaction."""
    if not rows:
        return 0
    upserts = [r for r in rows if not r.get(REDACT)]
    with months_ready(r["created_at"] for r in upserts) as asks, conn.transaction():
        if asks:
            ensure_partitions(conn, (r["created_at"] for r in upserts))
        with conn.cursor() as cur:
            for redaction, run in itertools.groupby(rows, key=lambda r: bool(r.get(REDACT))):
                if not redaction:
                    cur.executemany(UPSERT_SQL, list(run))
                    continue
                for row in run:
                    cur.execute(REDACT_SQL, row)
                    logger.info("audit_principal_redacted", tenant_id=row["tenant_id"],
                                project_id=row["project_id"], rows=cur.rowcount)
            if upserts:
                cur.execute(FILL_ROOTS_SQL, {
                    "ids": sorted({r["command_id"] for r in upserts if r.get("parent_command_id")}),
                    "since": min(r["created_at"] for r in upserts),
                })
    return len(rows)


__all__ = [
    "FILL_ROOTS_SQL", "REDACT", "REDACT_SQL", "SCHEMA", "TABLE", "UPSERT_SQL", "ensure_partitions",
    "forget_partitions", "month_start", "months_ready",
    "next_month", "parse_created_at", "partition_name", "redaction_from_event", "row_from_event", "write_rows",
]
