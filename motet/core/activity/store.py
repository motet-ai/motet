"""
Motet - The activity record: rows in Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    ``audit.activity_entries`` from the tenant's activity stream: the
    ingest turns each stream entry into a row (``row_from_activity_event``)
    and writes a batch in stream order (``write_activity``): an entry is
    inserted (once: a re-read entry is a no-op), a tombstone deletes the
    conversation's or the person's entries written before it. Retention
    deletes entries past ``expires_at`` (``delete_expired``). Readers list
    a command's entries (``command_entries``), the action record's entries
    (``action_entries``) or one entry (``get_entry``), and open one's
    sealed part (``open_entry``) after the access check.

Dependencies:
    - motet.core.activity.record: stream entry kinds, entry keys
    - motet.core.privacy.sealed_record: open_content
    - motet.core.cost.usage_record.read_connection: the API's read login

Usage:
    from motet.core.activity.store import command_entries, open_entry

    entries = command_entries("acme", "cmd-1")
    content = open_entry(entries[0])

Notes:
    - Tombstones run in the order they were appended with the entries, in
      the ingest's one transaction per batch.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from motet.core.activity.record import KIND_ENTRY, KIND_FORGET, entry_key

TABLE = "audit.activity_entries"
COLUMNS = (
    "entry_id", "tenant_id", "project_id", "principal_id", "conversation_id", "task_id", "command_id",
    "parent_command_id", "command_type", "tool_name", "level", "status", "error_class", "duration_ms", "grant_id",
    "created_at", "expires_at", "sealed", "agent_id", "target", "approval_id",
)
_PUBLIC = tuple(c for c in COLUMNS if c != "sealed")


def row_from_activity_event(_entry_id: str, fields: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """An entry or a tombstone as the ingest writes it; None for anything else (dropped, logged by the ingest)."""
    kind = fields.get("kind")
    if kind == KIND_FORGET:
        if not (fields.get("conversation_id") or fields.get("principal_id")):
            return None
        return {"op": KIND_FORGET, "tenant_id": fields.get("tenant_id") or "",
                "conversation_id": fields.get("conversation_id") or "",
                "principal_id": fields.get("principal_id") or "", "project_id": fields.get("project_id") or ""}
    if kind != KIND_ENTRY or not fields.get("entry_id") or not fields.get("command_id"):
        return None
    row: Dict[str, Any] = {"op": KIND_ENTRY}
    for column in COLUMNS:
        row[column] = fields.get(column) or ""
    row["duration_ms"] = int(row["duration_ms"]) if str(row["duration_ms"]).isdigit() else None
    row["sealed"] = row["sealed"] or None
    if row["level"] not in ("diagnostics", "actions") or not row["created_at"] or not row["expires_at"]:
        return None
    return row


_INSERT = (f"INSERT INTO {TABLE} ({', '.join(COLUMNS)}) VALUES ({', '.join(['%s'] * len(COLUMNS))}) "
           "ON CONFLICT (tenant_id, entry_id) DO NOTHING")


def write_activity(conn: Any, rows: List[Dict[str, Any]]) -> int:
    """Apply a batch in order in one transaction: insert entries, delete what each tombstone names."""
    written = 0
    if not rows:
        return 0
    with conn.transaction(), conn.cursor() as cur:
        for row in rows:
            if row["op"] == KIND_ENTRY:
                cur.execute(_INSERT, tuple(row[c] for c in COLUMNS))
                written += 1
            elif row["conversation_id"]:
                cur.execute(f"DELETE FROM {TABLE} WHERE tenant_id = %s AND conversation_id = %s",
                            (row["tenant_id"], row["conversation_id"]))
            else:
                project_clause = ""
                params: Tuple[Any, ...] = (row["tenant_id"], row["principal_id"])
                if row["project_id"]:
                    project_clause, params = " AND project_id = %s", params + (row["project_id"],)
                cur.execute(f"DELETE FROM {TABLE} WHERE tenant_id = %s AND principal_id = %s{project_clause}", params)
    return written


def delete_expired(conn: Any, *, batch: int = 5000) -> int:
    """Delete entries past ``expires_at``, a batch at a time; how many went."""
    deleted = 0
    while True:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(f"DELETE FROM {TABLE} WHERE ctid IN (SELECT ctid FROM {TABLE} WHERE expires_at < now() "
                        "LIMIT %s)", (batch,))
            count = cur.rowcount or 0
        deleted += count
        if count < batch:
            return deleted


def delete_tenant(conn: Any, tenant_id: str) -> int:
    """Every entry of a deleted tenant."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(f"DELETE FROM {TABLE} WHERE tenant_id = %s", (tenant_id,))
        return cur.rowcount or 0


def command_entries(tenant_id: str, command_id: str) -> List[Dict[str, Any]]:
    """A command's entries, newest first, with their sealed parts (still sealed)."""
    from motet.core.cost.usage_record import read_connection

    with read_connection(tenant_id) as cur:
        cur.execute(f"SELECT {', '.join(COLUMNS)} FROM {TABLE} WHERE tenant_id = %s AND command_id = %s "
                    "AND expires_at > now() ORDER BY created_at DESC LIMIT 20", (tenant_id, command_id))
        return [_row(values) for values in cur.fetchall()]


def _row(values: Any) -> Dict[str, Any]:
    row = dict(zip(COLUMNS, values))
    for column in ("created_at", "expires_at"):
        if isinstance(row[column], datetime):
            row[column] = row[column].isoformat()
    if isinstance(row["sealed"], str):
        row["sealed"] = json.loads(row["sealed"])
    return row


def action_entries(tenant_id: str, *, project_ids: Optional[List[str]] = None, agent_id: Optional[str] = None,
                   principal_id: Optional[str] = None, conversation_id: Optional[str] = None,
                   before: Optional[str] = None, since: Optional[str] = None,
                   limit: int = 50) -> List[Dict[str, Any]]:
    """The tenant's action record entries, newest first, narrowed by project, agent, person and conversation.

    ``before`` (an entry's ``created_at``) pages back and ``since`` stops at
    a time; entries keep their sealed parts (still sealed).
    """
    from motet.core.cost.usage_record import read_connection

    clauses = ["tenant_id = %s", "level = 'actions'", "expires_at > now()"]
    params: List[Any] = [tenant_id]
    if project_ids is not None:
        clauses.append("project_id = ANY(%s)")
        params.append(list(project_ids))
    for column, value in (("agent_id", agent_id), ("principal_id", principal_id),
                          ("conversation_id", conversation_id)):
        if value:
            clauses.append(f"{column} = %s")
            params.append(value)
    if before:
        clauses.append("created_at < %s")
        params.append(before)
    if since:
        clauses.append("created_at >= %s")
        params.append(since)
    with read_connection(tenant_id) as cur:
        cur.execute(f"SELECT {', '.join(COLUMNS)} FROM {TABLE} WHERE {' AND '.join(clauses)} "
                    "ORDER BY created_at DESC LIMIT %s", (*params, max(1, min(int(limit), 200))))
        return [_row(values) for values in cur.fetchall()]


def get_entry(tenant_id: str, entry_id: str) -> Optional[Dict[str, Any]]:
    """One entry (any level) with its sealed part, or None when it is gone or expired."""
    from motet.core.cost.usage_record import read_connection

    with read_connection(tenant_id) as cur:
        cur.execute(f"SELECT {', '.join(COLUMNS)} FROM {TABLE} WHERE tenant_id = %s AND entry_id = %s "
                    "AND expires_at > now()", (tenant_id, entry_id))
        found = cur.fetchone()
        return _row(found) if found else None


def public_part(entry: Dict[str, Any]) -> Dict[str, Any]:
    """An entry's metadata: what any admin it concerns reads."""
    return {c: entry.get(c) for c in _PUBLIC}


def open_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """An entry's content (data and outcome); only after the access check let the reader through."""
    from motet.core.privacy.sealed_record import open_content

    if not entry.get("sealed"):
        return {}
    return open_content(entry["sealed"], key=entry_key(entry["tenant_id"], entry["entry_id"]),
                        tenant_id=entry["tenant_id"], project_id=entry.get("project_id") or "",
                        principal_id=entry.get("principal_id") or "")


__all__ = [
    "COLUMNS", "TABLE", "action_entries", "command_entries", "delete_expired", "delete_tenant", "get_entry",
    "open_entry", "public_part", "row_from_activity_event", "write_activity",
]
