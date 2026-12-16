"""
Motet - Command audit reader: scoped history queries

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-13

Description:
    Reads ``audit.command_events`` for the API and the platform admin tools.
    Every API query runs in its own transaction under a role chosen for the
    caller, so row-level security enforces the scope even if a filter were
    wrong: ``motet_audit_reader`` with ``motet.tenant_id`` set to the
    caller's tenant, or ``motet_audit_admin`` for a platform admin. The
    API's database login (``motet_audit_api``) is NOINHERIT and reads
    nothing without one of those roles. The platform worker reads with its
    ingest login (``switch_role=False``), whose role sees every tenant, so
    the query's tenant filter is the scope there.

    Results are newest first with keyset pagination on the primary key
    (``created_at``, ``tenant_id``, ``command_id``): the cursor is the last
    row's key, so a page is stable while new rows arrive.

    ``list_tasks`` folds the rows into one per task (its first command's
    time, its root command's type and its latest slice's status, how many
    distinct commands ran and failed: a resumable command has a row per
    slice) for the operational task list, optionally only the tasks a given
    root command type started; ``task_commands`` reads one
    task's rows whole (up to ``TASK_FLOW_LIMIT``) for its flow. API actions
    (``api.*``) are not counted, and a task the API alone recorded
    (``record_api_action`` under a target such as ``approvers:acme``: a
    setting changed, an approver assigned) is not a run.

Dependencies:
    - psycopg: one connection per query (``MOTET_AUDIT_READ_DATABASE_URL``)

Usage:
    from motet.core.audit.reader import AuditQuery, list_events
    rows, cursor = list_events(AuditQuery(tenant_id="acme", principal_id="u1", limit=50), admin=False)
    tasks = list_tasks(AuditQuery(tenant_id="acme", since=since, limit=100), admin=False)
    rows, truncated = task_commands("acme", "task-1", admin=False)

Notes:
    - One short connection per query; Manage's views, the CLI and the
      platform admin tools are the callers. A pool comes when traffic needs it.
    - ``record_admin_read`` puts a platform admin's cross-tenant read on the
      audit record itself (tenant ``platform``, type ``api.audit_read``);
      ``note_cross_tenant_read`` decides whether a read is one (another
      organization, or every one), for every API that reads for a platform
      admin.
"""

from __future__ import annotations

import base64
import json
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import structlog

from motet.core.audit.store import TABLE

logger = structlog.get_logger(__name__)

MAX_LIMIT = 200
#: The most commands one task's flow reads.
TASK_FLOW_LIMIT = 2000
TASK_COLUMNS = (
    "tenant_id", "task_id", "started_at", "last_at", "command_count", "failed_count", "root_command_type",
    "root_status", "principal_id", "conversation_id", "project_id",
)
COLUMNS = (
    "created_at", "command_id", "command_type", "task_id", "root_command_id", "parent_command_id",
    "conversation_id", "tenant_id", "principal_id", "project_id", "worker_id", "agent_id", "model_provider",
    "model_name", "dispatched_at", "started_at", "finished_at", "duration_ms", "status", "resume_epoch",
    "error_class", "recorded_by", "detail", "tool_name", "workflow_id", "loop_iteration",
    "subject_id", "access_basis", "grant_id", "item_ref",
)
#: ``AuditQuery.reads``: the exceptions to privacy ("Access to people's data") ...
READS_EXCEPTIONS = "exceptions"
#: ... or every recorded read of a file (opens and downloads by anyone but the owner).
READS_FILES = "files"
#: ... or every read of a credential (a bundle's read of a vault row, and each use of a person's lockbox entry).
READS_CREDENTIALS = "credentials"
#: A credential read's command type starts with this (``motet.core.audit.events.CREDENTIAL_READ_PREFIX``).
CREDENTIAL_READ_TYPE_PREFIX = "credential_read:"
#: A task's root row: the command no other started (a resumed root keeps its id as its own root).
ROOT_PREDICATE = "(command_id = root_command_id OR COALESCE(parent_command_id, '') = '')"

READ_ROLE = "motet_audit_reader"
ADMIN_ROLE = "motet_audit_admin"


@dataclass
class AuditQuery:
    """One history query. ``tenant_id`` None means every tenant (platform admins only)."""

    tenant_id: Optional[str] = None
    principal_id: Optional[str] = None
    command_type: Optional[str] = None
    status: Optional[str] = None
    conversation_id: Optional[str] = None
    task_id: Optional[str] = None
    worker_id: Optional[str] = None
    #: The task list only: tasks whose root command is of this type (what started them).
    root_command_type: Optional[str] = None
    subject_id: Optional[str] = None
    access_basis: Optional[str] = None
    grant_id: Optional[str] = None
    #: Only access rows: ``READS_EXCEPTIONS`` (case, reason, support share,
    #: approval, review) or ``READS_FILES`` (every recorded open or download of a file).
    reads: Optional[str] = None
    #: Only rows this side recorded: what used a lockbox entry (``mcp:<server>``) on a credential-read row.
    recorded_by: Optional[str] = None
    since: Optional[datetime] = None
    until: Optional[datetime] = None
    limit: int = 50
    cursor: Optional[str] = None


def read_database_url() -> str:
    """The API's audit read URL; empty when this process has none."""
    return (os.environ.get("MOTET_AUDIT_READ_DATABASE_URL") or "").strip()


@contextmanager
def scoped_cursor(url: str, tenant_id: Optional[str], *, admin: bool = False, switch_role: bool = True,
                  connect: Optional[Callable[..., Any]] = None) -> Iterator[Any]:
    """A cursor in one transaction that reads ``tenant_id``'s rows, or every tenant's with ``admin``.

    With ``switch_role`` (the API's read login) the transaction runs under
    ``motet_audit_reader`` with ``motet.tenant_id`` set, or under
    ``motet_audit_admin``; row-level security enforces the scope. Without it
    the login's own role applies (the platform worker's ingest login).
    """
    if connect is None:
        import psycopg

        connect = psycopg.connect
    with connect(url, autocommit=True) as conn:
        with conn.transaction(), conn.cursor() as cur:
            if switch_role:
                if admin:
                    cur.execute(f"SET LOCAL ROLE {ADMIN_ROLE}")
                else:
                    if not tenant_id:
                        raise ValueError("a non-admin audit read needs a tenant")
                    cur.execute(f"SET LOCAL ROLE {READ_ROLE}")
                    cur.execute("SELECT set_config('motet.tenant_id', %s, true)", (tenant_id,))
            yield cur


def table_identifier() -> Any:
    """``audit.command_events`` as a psycopg identifier."""
    from psycopg import sql

    schema, table = TABLE.split(".")
    return sql.Identifier(schema, table)


def encode_cursor(created_at: datetime, tenant_id: str, command_id: str) -> str:
    raw = json.dumps([created_at.isoformat(), tenant_id, command_id]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> Tuple[datetime, str, str]:
    """(created_at, tenant_id, command_id) from a cursor; ValueError when it is not one of ours."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        created_at, tenant_id, command_id = json.loads(base64.urlsafe_b64decode(padded.encode()))
        return datetime.fromisoformat(created_at), str(tenant_id), str(command_id)
    except Exception as exc:
        raise ValueError("invalid cursor") from exc


def _filters(q: AuditQuery, params: Dict[str, Any], *, columns: Tuple[str, ...]) -> List[Any]:
    """The WHERE clauses for ``q``'s filters on ``columns`` and its window, adding their parameters."""
    from psycopg import sql

    clauses: List[Any] = []
    for column in columns:
        value = getattr(q, column)
        if value:
            clauses.append(sql.SQL("{} = {}").format(sql.Identifier(column), sql.Placeholder(column)))
            params[column] = value
    if q.since:
        clauses.append(sql.SQL("created_at >= {}").format(sql.Placeholder("since")))
        params["since"] = q.since
    if q.until:
        clauses.append(sql.SQL("created_at < {}").format(sql.Placeholder("until")))
        params["until"] = q.until
    return clauses


def build_query(q: AuditQuery, *, cap: int = MAX_LIMIT) -> Tuple[Any, Dict[str, Any]]:
    """The SELECT and its parameters for ``q`` (limit + 1 rows, to know whether there is a next page)."""
    from psycopg import sql

    params: Dict[str, Any] = {"limit": min(max(1, int(q.limit)), cap) + 1}
    clauses = _filters(q, params, columns=(
        "tenant_id", "principal_id", "command_type", "status", "conversation_id", "task_id", "worker_id",
        "subject_id", "access_basis", "grant_id"))
    if q.reads == READS_EXCEPTIONS:
        from motet.core.privacy.access import EXCEPTIONAL_BASES

        clauses.append(sql.SQL("access_basis = ANY({})").format(sql.Placeholder("exceptional_bases")))
        params["exceptional_bases"] = sorted(b.value for b in EXCEPTIONAL_BASES)
    elif q.reads == READS_FILES:
        clauses.append(sql.SQL("access_basis IS NOT NULL AND left(item_ref, 5) = 'file:'"))
    elif q.reads == READS_CREDENTIALS:
        clauses.append(sql.SQL("left(COALESCE(command_type, ''), {length}) = {prefix}").format(
            length=sql.Literal(len(CREDENTIAL_READ_TYPE_PREFIX)), prefix=sql.Placeholder("credential_read_prefix")))
        params["credential_read_prefix"] = CREDENTIAL_READ_TYPE_PREFIX
    elif q.reads is not None:
        raise ValueError(f"unknown reads filter: {q.reads!r}")
    if q.recorded_by:
        clauses.append(sql.SQL("{} = ANY(recorded_by)").format(sql.Placeholder("recorded_by")))
        params["recorded_by"] = q.recorded_by
    if q.cursor:
        params["cursor_at"], params["cursor_tenant"], params["cursor_id"] = decode_cursor(q.cursor)
        clauses.append(sql.SQL("(created_at, tenant_id, command_id) < ({}, {}, {})").format(
            sql.Placeholder("cursor_at"), sql.Placeholder("cursor_tenant"), sql.Placeholder("cursor_id")))
    where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(clauses) if clauses else sql.SQL("")
    query = sql.SQL("SELECT {cols} FROM {table}{where} ORDER BY created_at DESC, tenant_id DESC, command_id DESC LIMIT {limit}").format(
        cols=sql.SQL(", ").join(sql.Identifier(c) for c in COLUMNS),
        table=table_identifier(), where=where, limit=sql.Placeholder("limit"),
    )
    return query, params


def list_events(q: AuditQuery, *, admin: bool, connect: Optional[Callable[..., Any]] = None,
                url: str = "", cap: int = MAX_LIMIT, switch_role: bool = True) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Rows for ``q`` newest first, and the next page's cursor (None on the last page).

    ``admin`` reads under ``motet_audit_admin``; otherwise ``q.tenant_id``
    is required and the read runs under ``motet_audit_reader`` scoped to it.
    ``switch_role=False`` reads under ``url``'s own login (the platform
    worker's ingest login, which sees every tenant), so ``q.tenant_id`` is
    the scope.
    """
    url = read_url(q.tenant_id, admin=admin, url=url)
    query, params = build_query(q, cap=cap)
    limit = params["limit"] - 1
    with scoped_cursor(url, q.tenant_id, admin=admin, switch_role=switch_role, connect=connect) as cur:
        cur.execute(query, params)
        fetched = cur.fetchall()
    rows = [dict(zip(COLUMNS, r)) for r in fetched[:limit]]
    last = rows[-1] if rows else None
    next_cursor = (
        encode_cursor(last["created_at"], last["tenant_id"], last["command_id"]) if last and len(fetched) > limit else None
    )
    return rows, next_cursor


def read_url(tenant_id: Optional[str], *, admin: bool, url: str = "") -> str:
    """The read URL for a query, once it is known the caller may make it."""
    if not admin and not tenant_id:
        raise ValueError("a non-admin audit read needs a tenant")
    url = url or read_database_url()
    if not url:
        raise RuntimeError("no audit read database URL (MOTET_AUDIT_READ_DATABASE_URL) on this process")
    return url


def build_task_query(q: AuditQuery) -> Tuple[Any, Dict[str, Any]]:
    """One row per task in ``q``'s window, newest task first (``q.limit`` tasks at most).

    ``q.root_command_type`` keeps the tasks whose root command (what started
    them) is of that type; the counts still cover every command of a kept task.
    """
    from psycopg import sql

    params: Dict[str, Any] = {"limit": min(max(1, int(q.limit)), MAX_LIMIT)}
    clauses = _filters(q, params, columns=("tenant_id", "principal_id", "conversation_id"))
    clauses.append(sql.SQL("task_id IS NOT NULL AND task_id <> '' AND left(COALESCE(command_type, ''), 4) <> 'api.'"))
    root = sql.SQL(ROOT_PREDICATE)
    root_type = sql.SQL("(array_agg(command_type ORDER BY created_at) FILTER (WHERE {root}))[1]").format(root=root)
    # Rows only the API recorded under a target ("approvers:acme", "tool_policy:acme") are not a run;
    # the same rows inside a real task (an approval asked and decided) stay with it.
    conditions: List[sql.Composable] = [sql.SQL("bool_or(recorded_by <> ARRAY['api']::text[])")]
    if q.root_command_type:
        conditions.append(sql.SQL("{root_type} = {value}").format(
            root_type=root_type, value=sql.Placeholder("root_command_type")))
        params["root_command_type"] = q.root_command_type
    having = sql.SQL(" HAVING ") + sql.SQL(" AND ").join(conditions)
    query = sql.SQL(
        "SELECT tenant_id, task_id, min(created_at), max(COALESCE(finished_at, started_at, created_at)), "
        "count(DISTINCT command_id), count(DISTINCT command_id) FILTER (WHERE status = 'failed'), "
        "{root_type}, "
        "(array_agg(status ORDER BY created_at DESC) FILTER (WHERE {root}))[1], "
        "(array_agg(principal_id ORDER BY created_at))[1], "
        "(array_agg(conversation_id ORDER BY created_at) FILTER (WHERE conversation_id IS NOT NULL))[1], "
        "(array_agg(project_id ORDER BY created_at))[1] "
        "FROM {table} WHERE {where} GROUP BY tenant_id, task_id{having} ORDER BY min(created_at) DESC LIMIT {limit}"
    ).format(root=root, root_type=root_type, table=table_identifier(),
             where=sql.SQL(" AND ").join(clauses), having=having, limit=sql.Placeholder("limit"))
    return query, params


def list_tasks(q: AuditQuery, *, admin: bool, connect: Optional[Callable[..., Any]] = None,
               url: str = "", switch_role: bool = True) -> List[Dict[str, Any]]:
    """Recent tasks in ``q``'s scope and window, newest first: one row each (``TASK_COLUMNS``)."""
    url = read_url(q.tenant_id, admin=admin, url=url)
    query, params = build_task_query(q)
    with scoped_cursor(url, q.tenant_id, admin=admin, switch_role=switch_role, connect=connect) as cur:
        cur.execute(query, params)
        return [dict(zip(TASK_COLUMNS, r)) for r in cur.fetchall()]


def task_commands(tenant_id: Optional[str], task_id: str, *, admin: bool, principal_id: Optional[str] = None,
                  connect: Optional[Callable[..., Any]] = None, url: str = "",
                  switch_role: bool = True) -> Tuple[List[Dict[str, Any]], bool]:
    """One task's commands, oldest first, and whether there were more than ``TASK_FLOW_LIMIT``."""
    rows, more = list_events(
        AuditQuery(tenant_id=tenant_id, principal_id=principal_id, task_id=task_id, limit=TASK_FLOW_LIMIT),
        admin=admin, connect=connect, url=url, cap=TASK_FLOW_LIMIT, switch_role=switch_role)
    return list(reversed(rows)), more is not None


def record_admin_read(principal_id: str, tenant_id: Optional[str], command_type: str = "api.audit_read") -> None:
    """Put a platform admin's read of another tenant (or all) on the audit record; never fails the read.

    ``command_type`` names what was read (``api.audit_read``, ``api.seat_log_read``).
    """
    try:
        from motet.core.audit.events import record_api_action
        from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID

        record_api_action({
            "command_id": str(uuid.uuid4()), "command_type": command_type,
            "task_id": f"tenant:{tenant_id or '*'}", "tenant_id": PLATFORM_TENANT_ID,
            "principal_id": principal_id, "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        })
    except Exception as exc:
        logger.warning("audit_admin_read_record_failed", error=str(exc))


def note_cross_tenant_read(principal_id: str, own_tenant: Optional[str], tenant_id: Optional[str], *,
                           platform_admin: bool, command_type: str = "api.audit_read") -> None:
    """A platform admin's read beyond their own organization (another one, or every one) goes on the record."""
    from motet.core.distributed.tenant_keys import normalize_tenant_id

    if platform_admin and (not tenant_id or normalize_tenant_id(tenant_id) != normalize_tenant_id(own_tenant)):
        record_admin_read(principal_id, tenant_id, command_type)


__all__ = [
    "ADMIN_ROLE", "AuditQuery", "COLUMNS", "MAX_LIMIT", "READ_ROLE", "TASK_COLUMNS", "TASK_FLOW_LIMIT",
    "build_query", "build_task_query", "decode_cursor", "encode_cursor", "list_events", "list_tasks",
    "note_cross_tenant_read", "read_database_url", "read_url", "record_admin_read", "ROOT_PREDICATE",
    "table_identifier", "scoped_cursor", "task_commands",
]
