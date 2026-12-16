"""
Motet - The activity record: writing entries

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    The activity record keeps what agents did, each entry in the public
    and sealed type (``motet.core.privacy.sealed_record``): in clear the
    metadata (ids, the command and tool, the outcome, timing), sealed under
    the tenant's key the content (the command's data and result). A seat or
    worker appends an entry to its tenant's stream
    ``{tenant}:activity:entries``; the platform's ingest writes it to
    ``audit.activity_entries``. Deleting a conversation or a person's data
    appends a tombstone the ingest applies in order, so an entry written
    before it is deleted with it.

    Levels: ``diagnostics`` records every command in a scope while a
    case's diagnostics part is open there (``diagnostics_for``); its
    entries are kept ``DIAGNOSTICS_KEEP_DAYS`` after the part ends.
    ``actions`` (the action record, ``record_action``) records one entry
    per tool call and one per turn where a tenant admin turned it on
    (``motet.core.oversight.action_record``): in clear the tool, the system
    it reached, the agent, the outcome, timing and the approval it ran
    under; sealed a call's arguments and result, a turn's message and
    reply. Under the organization's ``off`` setting the entry keeps its
    clear part only.

Dependencies:
    - motet.core.privacy.sealed_record: SealedRecord
    - motet.core.distributed.redis_manager: the portal client the audit stream uses

Usage:
    from motet.core.activity.record import diagnostics_for, record_command

    scope = diagnostics_for("acme", "default")   # (grant_id, until) or None
    record_command(envelope, command, outcome, scope=scope, duration_ms=120)
    record_action(envelope, command, outcome, retention_days=90, keep_content=True, status="completed")

Notes:
    - The diagnostics scope is read from the tenant's projection
      ``{tenant}:tenant:diagnostics`` (fields ``tenant`` and
      ``project:<id>``, each ``<grant_id>|<until epoch>``), cached in the
      process for ``SCOPE_CACHE_SECONDS``. A missing value means off.
    - Appending never raises into the command: a failure is logged at
      warning.
    - The command's result is sealed into an entry from its outcome, which
      holds it.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional, Tuple

import structlog

logger = structlog.get_logger(__name__)

STREAM_LOGICAL = "activity:entries"
PROJECTION_LOGICAL = "tenant:diagnostics"
LEVEL_DIAGNOSTICS = "diagnostics"
LEVEL_ACTIONS = "actions"
#: How long a diagnostics entry is kept after the part that recorded it ends.
DIAGNOSTICS_KEEP_DAYS = 7
SCOPE_CACHE_SECONDS = 15.0
STREAM_MAXLEN = 50_000
KIND_ENTRY = "entry"
KIND_FORGET = "forget"

_scope_cache: Dict[Tuple[str, str], Tuple[float, Optional[Tuple[str, float]]]] = {}


def stream_key(tenant_id: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, STREAM_LOGICAL)


def projection_key(tenant_id: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, PROJECTION_LOGICAL)


def entry_key(tenant_id: str, entry_id: str) -> str:
    """The key an entry's sealed part is bound to."""
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, f"activity:{entry_id}")


def _client() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client("activity")


def parse_scope_value(raw: Any) -> Optional[Tuple[str, float]]:
    """``<grant_id>|<until epoch>`` as (grant_id, until); None when unreadable or ended."""
    from motet.core.utils.redis_decode import redis_text

    text = redis_text(raw) if raw is not None else ""
    grant_id, _, until = text.partition("|")
    try:
        end = float(until)
    except ValueError:
        return None
    return (grant_id, end) if grant_id and end > time.time() else None


def diagnostics_for(tenant_id: Optional[str], project_id: Optional[str]) -> Optional[Tuple[str, float]]:
    """The open diagnostics part covering the tenant (or its project): (grant_id, until epoch), or None."""
    if not tenant_id:
        return None
    cache_key = (str(tenant_id), str(project_id or ""))
    now = time.monotonic()
    cached = _scope_cache.get(cache_key)
    if cached and now - cached[0] < SCOPE_CACHE_SECONDS:
        found = cached[1]
        return found if found and found[1] > time.time() else None
    found = None
    try:
        values = _client().hmget(projection_key(str(tenant_id)), ["tenant", f"project:{project_id or ''}"])
        scopes = [parse_scope_value(v) for v in values or []]
        live = [s for s in scopes if s is not None]
        found = max(live, key=lambda s: s[1]) if live else None
    except Exception as exc:  # recording more is best effort; the command runs either way
        logger.warning("activity_diagnostics_scope_unreadable", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
    _scope_cache[cache_key] = (now, found)
    return found


def _command_data(command: Any) -> Any:
    data = getattr(command, "data", None)
    if data is not None and hasattr(data, "model_dump"):
        return data.model_dump(mode="json")
    if data is not None:
        return data
    specific = getattr(command, "_get_command_specific_data", None)
    return specific() if callable(specific) else None


def _append(tenant_id: str, fields: Dict[str, str]) -> None:
    _client().xadd(stream_key(tenant_id), fields, maxlen=STREAM_MAXLEN, approximate=True)


def record_command(envelope: Mapping[str, Any], command: Any, outcome: Optional[Mapping[str, Any]], *,
                   scope: Tuple[str, float], status: str, error_class: str = "",
                   duration_ms: Optional[int] = None, tool_name: str = "") -> Optional[str]:
    """Append one diagnostics entry for a finished command: its metadata in clear, its data and result sealed.

    Returns the entry id, or None when it could not be appended (logged).
    """
    from motet.core.privacy.sealed_record import SealedRecord

    tenant_id = str(envelope.get("tenant_id") or "")
    if not tenant_id:
        return None
    project_id = str(envelope.get("project_id") or "")
    principal_id = str(envelope.get("principal_id") or "")
    entry_id = str(uuid.uuid4())
    grant_id, until = scope
    now = datetime.now(timezone.utc)
    expires = datetime.fromtimestamp(until, tz=timezone.utc) + timedelta(days=DIAGNOSTICS_KEEP_DAYS)
    try:
        content = {"data": _command_data(command), "outcome": dict(outcome or {})}
        stored = SealedRecord(public={}, content=content).seal(
            key=entry_key(tenant_id, entry_id), tenant_id=tenant_id, project_id=project_id, principal_id=principal_id)
        _append(tenant_id, {
            "kind": KIND_ENTRY, "entry_id": entry_id, "tenant_id": tenant_id, "project_id": project_id,
            "principal_id": principal_id, "conversation_id": str(envelope.get("conversation_id") or ""),
            "task_id": str(envelope.get("task_id") or ""), "command_id": str(envelope.get("command_id") or ""),
            "parent_command_id": str(envelope.get("parent_command_id") or ""),
            "command_type": str(envelope.get("command_type") or ""), "tool_name": tool_name,
            "level": LEVEL_DIAGNOSTICS, "status": status, "error_class": error_class,
            "duration_ms": "" if duration_ms is None else str(int(duration_ms)), "grant_id": grant_id,
            "created_at": now.isoformat(), "expires_at": expires.isoformat(),
            "sealed": json.dumps(stored["sealed"], separators=(",", ":")),
        })
        return entry_id
    except Exception as exc:  # the command already finished; a lost entry is logged, never raised
        logger.warning("activity_entry_not_recorded", tenant_id=tenant_id, command_id=envelope.get("command_id"),
                       error=str(exc), error_type=type(exc).__name__)
        return None


TURN_COMMAND_TYPES = frozenset({"core.agent_turn", "core.resume_agent_turn"})
TOOL_COMMAND_TYPE = "core.tool_execution"


def target_system(tool_name: str) -> str:
    """The system a tool reaches: ``mcp.github`` for an MCP server's tools, else the name's first part."""
    parts = (tool_name or "").split(".")
    if parts[0] == "mcp" and len(parts) > 2:
        return ".".join(parts[:2])
    return parts[0] if len(parts) > 1 else ""


def _response_data(outcome: Optional[Mapping[str, Any]]) -> Any:
    """What the command returned (inside its response envelope)."""
    if not isinstance(outcome, Mapping):
        return None
    inner = outcome.get("result")
    if isinstance(inner, Mapping) and "data" in inner:
        return inner.get("data")
    return outcome.get("data", inner)


def _last_user_message(data: Any) -> str:
    messages = data.get("messages") if isinstance(data, Mapping) else None
    for message in reversed(messages if isinstance(messages, list) else []):
        role = message.get("role") if isinstance(message, Mapping) else getattr(message, "role", None)
        if role == "user":
            content = message.get("content") if isinstance(message, Mapping) else getattr(message, "content", None)
            return content if isinstance(content, str) else json.dumps(content, default=str)
    return ""


def action_content(command_type: str, command: Any, outcome: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The sealed part of an actions entry: a tool call's arguments and result, a turn's message and reply."""
    data = _command_data(command)
    result = _response_data(outcome)
    if command_type in TURN_COMMAND_TYPES:
        reply = result.get("final_response") if isinstance(result, Mapping) else None
        return {"data": {"message": _last_user_message(data)}, "outcome": {"reply": reply or ""}}
    arguments = data if not isinstance(data, Mapping) else {
        "tool_name": data.get("tool_name"), "parameters": data.get("parameters"),
        "tool_call_id": data.get("tool_call_id")}
    return {"data": arguments, "outcome": result}


def record_action(envelope: Mapping[str, Any], command: Any, outcome: Optional[Mapping[str, Any]], *,
                  retention_days: int, keep_content: bool, status: str, error_class: str = "",
                  duration_ms: Optional[int] = None, tool_name: str = "", agent_id: str = "",
                  approval_id: str = "") -> Optional[str]:
    """Append one actions entry for a tool call or a turn; its content sealed only when ``keep_content``.

    Returns the entry id, or None when it could not be appended (logged).
    """
    from motet.core.privacy.sealed_record import SealedRecord

    tenant_id = str(envelope.get("tenant_id") or "")
    if not tenant_id:
        return None
    project_id = str(envelope.get("project_id") or "")
    principal_id = str(envelope.get("principal_id") or "")
    command_type = str(envelope.get("command_type") or "")
    entry_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    try:
        sealed = ""
        if keep_content:
            content = action_content(command_type, command, dict(outcome or {}))
            stored = SealedRecord(public={}, content=content).seal(
                key=entry_key(tenant_id, entry_id), tenant_id=tenant_id, project_id=project_id,
                principal_id=principal_id)
            sealed = json.dumps(stored["sealed"], separators=(",", ":"))
        _append(tenant_id, {
            "kind": KIND_ENTRY, "entry_id": entry_id, "tenant_id": tenant_id, "project_id": project_id,
            "principal_id": principal_id, "conversation_id": str(envelope.get("conversation_id") or ""),
            "task_id": str(envelope.get("task_id") or ""), "command_id": str(envelope.get("command_id") or ""),
            "parent_command_id": str(envelope.get("parent_command_id") or ""), "command_type": command_type,
            "tool_name": tool_name, "agent_id": agent_id, "target": target_system(tool_name),
            "approval_id": approval_id, "level": LEVEL_ACTIONS, "status": status, "error_class": error_class,
            "duration_ms": "" if duration_ms is None else str(int(duration_ms)), "grant_id": "",
            "created_at": now.isoformat(), "expires_at": (now + timedelta(days=retention_days)).isoformat(),
            "sealed": sealed,
        })
        return entry_id
    except Exception as exc:  # the command already finished; a lost entry is logged, never raised
        logger.warning("action_entry_not_recorded", tenant_id=tenant_id, command_id=envelope.get("command_id"),
                       error=str(exc), error_type=type(exc).__name__)
        return None


def forget(tenant_id: str, *, conversation_id: Optional[str] = None, principal_id: Optional[str] = None,
           project_id: Optional[str] = None) -> None:
    """Delete the entries of a conversation, or of a person (in a project when named): a tombstone on the stream.

    Raises when it cannot be appended: a deletion that silently left entries behind would break its promise.
    """
    if not (conversation_id or principal_id):
        raise ValueError("forget names a conversation or a person")
    _append(tenant_id, {
        "kind": KIND_FORGET, "entry_id": str(uuid.uuid4()), "tenant_id": tenant_id,
        "conversation_id": conversation_id or "", "principal_id": principal_id or "", "project_id": project_id or "",
        "created_at": datetime.now(timezone.utc).isoformat(),
    })


__all__ = [
    "DIAGNOSTICS_KEEP_DAYS", "KIND_ENTRY", "KIND_FORGET", "LEVEL_ACTIONS", "LEVEL_DIAGNOSTICS", "PROJECTION_LOGICAL",
    "STREAM_LOGICAL", "TOOL_COMMAND_TYPE", "TURN_COMMAND_TYPES", "action_content", "diagnostics_for", "entry_key",
    "forget", "parse_scope_value", "projection_key", "record_action", "record_command", "stream_key",
    "target_system",
]
