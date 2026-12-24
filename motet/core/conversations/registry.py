"""
Motet - Conversation Registry

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Redis-backed registry of conversations per (project_id, tenant_id, principal_id) for the
    Conversations API. Enables listing, creating, updating, and removing conversation
    metadata (id, title, created_at, updated_at, agent_id, surface_id,
    parent_conversation_id, root_conversation_id, optional turn_agent_id
    and spawn_contract) so the chat UI
    can restore the conversation list on page refresh. Uses project_id
    for isolation across deployment environments (e.g. production vs staging), consistent
    with memory. Supports agent and surface scoping for list filtering.

Dependencies:
    - motet.core.distributed.redis_manager: the portal-aware client
    - motet.core.records.change_log: every row write and removal is logged
    - motet.core.security.encrypted_payload_store: the title sealed under the tenant's key

Usage:
    from motet.core.conversations.registry import (
        list_conversations_sync,
        register_or_touch_conversation_sync,
        remove_conversation_sync,
    )
    convs = list_conversations_sync("default", "t1", "p1")
    register_or_touch_conversation_sync("default", "t1", "p1", "conv-123", title="My Chat",
        agent_id="core.default", surface_id="demo_chat")
    remove_conversation_sync("default", "t1", "p1", "conv-123")

Notes:
    - Registering a conversation for the first time publishes
      ``core.conversation_created`` on the tenant's event channel (ids,
      never the title, which is sealed in the row). A new top-level
      conversation gets the person's default own workspace attached, when
      they marked one (``own_workspaces.attach_default``).
    - Uses client_id "conversation_registry"; logical key conv:{project_id}:{principal_id},
      stored as {tenant_id}:conv:…, a hash with one field per conversation
      (its row as JSON), so two conversations' writes never touch each other.
      Each write or removal is one transaction with its change in the
      tenant's change log. Listed by updated_at desc.
    - agent_id/surface_id set on create, backfilled on touch if missing.
    - turn_agent_id / spawn_contract are optional child-follow-up fields;
      also backfilled on touch when missing.
    - ``memory_extraction`` (absent means on) is the person's "don't
      remember this chat": ``set_memory_extraction_sync`` turns it off or
      on (``create`` registers a new chat first, so it can be set before
      the first turn), ``memory_extraction_enabled_sync`` reads it for
      background fact extraction and summaries.
    - ``list_project_conversations_sync`` lists every person's rows in a
      project for an admin (owner, dates, agent, surface, parent; never the
      title, which stays sealed and unopened).
    - list_descendant_conversations_from_registry_sync walks the
      parent_conversation_id rows; conversation delete merges it with the
      lineage index.
    - The title is the person's words (Chat Explorer saves the first
      message), so the stored row holds it sealed: ``title_sealed``, an
      envelope under the tenant's key bound to the row's tenant, project,
      principal and conversation (context ``conversation_title``). Readers
      get ``title`` opened; a title that does not open reads as None with
      ``read_errors: {"title": "record_unreadable"}``, never as absent.
      The ids, times, agent and surface stay in clear for lookup.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

import structlog

from ..distributed.redis_manager import get_portal_redis_client
from ..records import change_log
from ..utils.redis_decode import redis_text
from ..distributed.tenant_keys import tenant_key

logger = structlog.get_logger(__name__)

REGISTRY_CLIENT_ID = "conversation_registry"
TITLE_CONTEXT = "conversation_title"


def _logical_registry_key(project_id: str, tenant_id: str, principal_id: str) -> str:
    if not (project_id and tenant_id and principal_id):
        raise ValueError(
            f"_registry_key requires non-empty project_id, tenant_id, and principal_id "
            f"(got project_id={project_id!r}, tenant_id={tenant_id!r}, principal_id={principal_id!r})"
        )
    return f"conv:{project_id}:{principal_id}"


def _registry_key(project_id: str, tenant_id: str, principal_id: str) -> str:
    return tenant_key(tenant_id, _logical_registry_key(project_id, tenant_id, principal_id))


def _client() -> Any:
    return get_portal_redis_client(REGISTRY_CLIENT_ID)


def _title_store() -> Any:
    from ..security.encrypted_payload_store import get_sync_encrypted_payload_store

    return get_sync_encrypted_payload_store(REGISTRY_CLIENT_ID)


def _title_binding(project_id: str, tenant_id: str, principal_id: str, conversation_id: str) -> tuple:
    """The key and isolation a row's title is sealed under: its logical row, tenant, project and principal."""
    from ..security.encrypted_payload_store import IsolationContext

    logical = _logical_registry_key(project_id, tenant_id, principal_id)
    return (f"{logical}:{conversation_id}",
            IsolationContext(tenant_id=tenant_id, project_id=project_id, principal_id=principal_id))


def seal_title(project_id: str, tenant_id: str, principal_id: str, conversation_id: str, title: str,
               *, store: Any = None) -> str:
    """The envelope (JSON text) a row stores as ``title_sealed`` for ``title``."""
    key, isolation = _title_binding(project_id, tenant_id, principal_id, conversation_id)
    mapping = (store or _title_store()).seal_json(key=key, payload=title, isolation=isolation, context=TITLE_CONTEXT)
    return str(mapping["_envelope"])


def _opened(project_id: str, tenant_id: str, principal_id: str, stored: Dict[str, Any]) -> Dict[str, Any]:
    """A stored row as readers see it: ``title`` opened from ``title_sealed``."""
    from ..security.record_errors import RecordUnreadable

    entry = {k: v for k, v in stored.items() if k != "title_sealed"}
    sealed = stored.get("title_sealed")
    if not sealed:
        entry["title"] = None
        return entry
    key, isolation = _title_binding(project_id, tenant_id, principal_id, str(stored.get("id") or ""))
    try:
        entry["title"] = _title_store().decrypt_json(
            key=key, data={"_envelope": sealed, "tenant_id": tenant_id, "project_id": project_id,
                           "principal_id": principal_id},
            isolation=isolation, context=TITLE_CONTEXT)
    except RecordUnreadable:
        entry["title"] = None
        entry["read_errors"] = {"title": "record_unreadable"}
    return entry


def _parse_row(raw: Any) -> Optional[Dict[str, Any]]:
    try:
        entry = json.loads(redis_text(raw))
    except ValueError:
        return None
    return entry if isinstance(entry, dict) and entry.get("id") else None


def _load_entries_sync(project_id: str, tenant_id: str, principal_id: str) -> List[Dict[str, Any]]:
    """Every registry row of the principal (one hash field per conversation), titles opened."""
    raw = _client().hgetall(_registry_key(project_id, tenant_id, principal_id)) or {}
    rows = [row for row in (_parse_row(value) for value in raw.values()) if row is not None]
    return [_opened(project_id, tenant_id, principal_id, row) for row in rows]


def conversation_times(project_id: str, tenant_id: str, principal_id: str) -> Dict[str, float]:
    """Each of the principal's conversations in the project and when it last had a turn (``updated_at``, epoch
    seconds; ``created_at`` when it has none), without opening titles."""
    raw = _client().hgetall(_registry_key(project_id, tenant_id, principal_id)) or {}
    out: Dict[str, float] = {}
    for value in raw.values():
        row = _parse_row(value)
        if row is not None:
            out[str(row["id"])] = float(row.get("updated_at") or row.get("created_at") or 0)
    return out


def _get_entry_sync(project_id: str, tenant_id: str, principal_id: str, conversation_id: str) -> Optional[Dict[str, Any]]:
    raw = _client().hget(_registry_key(project_id, tenant_id, principal_id), conversation_id)
    row = _parse_row(raw) if raw is not None else None
    return _opened(project_id, tenant_id, principal_id, row) if row is not None else None


def _put_entry_sync(project_id: str, tenant_id: str, principal_id: str, entry: Dict[str, Any]) -> None:
    """Write one row (its title sealed) and log its change, in one transaction."""
    logical = _logical_registry_key(project_id, tenant_id, principal_id)
    stored = {k: v for k, v in entry.items() if k not in ("title", "read_errors")}
    title = entry.get("title")
    if title is not None:
        stored["title_sealed"] = seal_title(project_id, tenant_id, principal_id, entry["id"], str(title))
    value = json.dumps(stored, separators=(",", ":"))
    pipe = _client().pipeline()
    pipe.hset(tenant_key(tenant_id, logical), entry["id"], value)
    change_log.put_field(pipe, tenant_id, logical, entry["id"], value, family="conversation")
    pipe.execute()


def _remove_entry_sync(project_id: str, tenant_id: str, principal_id: str, conversation_id: str) -> bool:
    if _get_entry_sync(project_id, tenant_id, principal_id, conversation_id) is None:
        return False
    logical = _logical_registry_key(project_id, tenant_id, principal_id)
    pipe = _client().pipeline()
    pipe.hdel(tenant_key(tenant_id, logical), conversation_id)
    change_log.delete(pipe, tenant_id, logical, family="conversation", member=conversation_id,
                      kind=change_log.KIND_FIELD)
    pipe.execute()
    return True


# Default agent when client omits agent_id (ADR-0083).
DEFAULT_AGENT_ID = "core.default"


def _matches_scope(
    c: Dict[str, Any],
    agent_id: str,
    surface_id: Optional[str],
) -> bool:
    """
    True if conversation c matches the requested agent_id (and surface_id if provided).
    Strict scoping only: records missing agent_id/surface_id never match filtered results.
    """
    c_agent = c.get("agent_id")
    c_surface = c.get("surface_id")

    # Agent must match exactly for scoped listing.
    agent_ok = c_agent == agent_id
    if not agent_ok:
        return False

    if surface_id is None:
        # No surface filter: include all for this agent
        return True
    # Surface filter: exact match only.
    return c_surface == surface_id


def _scoped(entries: List[Dict[str, Any]], limit: int, agent_id: Optional[str],
            surface_id: Optional[str]) -> List[Dict[str, Any]]:
    effective_agent = agent_id if agent_id is not None else DEFAULT_AGENT_ID
    convs = [c for c in entries if _matches_scope(c, effective_agent, surface_id)]
    convs.sort(key=lambda c: float(c.get("updated_at") or c.get("created_at") or 0), reverse=True)
    return convs[:limit]


def list_conversations_sync(
    project_id: str,
    tenant_id: str,
    principal_id: str,
    limit: int = 100,
    agent_id: Optional[str] = None,
    surface_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Sync version: list conversations for a principal in a tenant (within a project). ADR-0083 filter semantics."""
    try:
        return _scoped(_load_entries_sync(project_id, tenant_id, principal_id), limit, agent_id, surface_id)
    except Exception as e:
        logger.warning("conversation_registry_list_failed", tenant_id=tenant_id, error=str(e))
        return []


#: Registry fields an admin listing may show: what a conversation is and when, never its title.
PROJECT_LISTING_FIELDS = ("id", "created_at", "updated_at", "agent_id", "surface_id", "parent_conversation_id")


def _scan_keys(client: Any, pattern: str) -> List[str]:
    """Every key matching ``pattern``, by SCAN cursor (the portal client serves no scan iterator)."""
    keys: List[str] = []
    cursor: Any = 0
    while True:
        cursor, batch = client.scan(cursor=cursor, match=pattern, count=500)
        keys.extend(redis_text(k) for k in batch or [])
        if not cursor or str(cursor) == "0":
            return sorted(set(keys))


def list_project_conversations_sync(project_id: str, tenant_id: str, *, owner_id: Optional[str] = None,
                                    limit: Optional[int] = 1000) -> Tuple[List[Dict[str, Any]], bool]:
    """Every person's conversations in the project, newest first, without titles; and whether more exist.

    One row per conversation with ``owner_id`` and ``PROJECT_LISTING_FIELDS``;
    the sealed title is never opened. ``owner_id`` reads one person's
    registry only. Raises when the registry cannot be read.
    """
    client = _client()
    if owner_id:
        keys = [_registry_key(project_id, tenant_id, owner_id)]
    else:
        keys = _scan_keys(client, _registry_key(project_id, tenant_id, "*"))
    prefix = tenant_key(tenant_id, f"conv:{project_id}:")
    rows: List[Dict[str, Any]] = []
    for key in keys:
        owner = key[len(prefix):]
        for value in (client.hgetall(key) or {}).values():
            row = _parse_row(value)
            if row is not None:
                rows.append({"owner_id": owner, **{f: row.get(f) for f in PROJECT_LISTING_FIELDS}})
    rows.sort(key=lambda r: float(r.get("updated_at") or r.get("created_at") or 0), reverse=True)
    if limit is None:
        return rows, False
    return rows[:limit], len(rows) > limit


def _backfill_registry_field(entry: Dict[str, Any], key: str, value: Any) -> None:
    """Set *key* on create or when the existing row is missing it."""
    if value is None:
        return
    if not entry.get(key):
        entry[key] = value


def register_or_touch_conversation_sync(
    project_id: str,
    tenant_id: str,
    principal_id: str,
    conversation_id: str,
    title: Optional[str] = None,
    agent_id: Optional[str] = None,
    surface_id: Optional[str] = None,
    parent_conversation_id: Optional[str] = None,
    root_conversation_id: Optional[str] = None,
    turn_agent_id: Optional[str] = None,
    spawn_contract: Optional[Dict[str, Any]] = None,
    started_from: Optional[str] = None,
) -> None:
    """Sync version: register or touch a conversation. Backfills agent_id/surface_id on touch if missing (ADR-0083)."""
    now = time.time()
    entry = _get_entry_sync(project_id, tenant_id, principal_id, conversation_id)
    created = entry is None
    if entry is None:
        entry = {"id": conversation_id, "title": title or "New Chat", "created_at": now}
    elif title is not None:
        entry["title"] = title
    entry["updated_at"] = now
    _backfill_registry_field(entry, "agent_id", agent_id)
    _backfill_registry_field(entry, "surface_id", surface_id)
    _backfill_registry_field(entry, "parent_conversation_id", parent_conversation_id)
    _backfill_registry_field(entry, "root_conversation_id", root_conversation_id)
    _backfill_registry_field(entry, "turn_agent_id", turn_agent_id)
    _backfill_registry_field(entry, "spawn_contract", spawn_contract)
    _backfill_registry_field(entry, "started_from", started_from)
    _put_entry_sync(project_id, tenant_id, principal_id, entry)
    if created and not entry.get("parent_conversation_id"):
        from motet.core.distributed.seats.own_workspaces import attach_default

        # The person's default own workspace, if they marked one; a child keeps its parent's or its own.
        attach_default(tenant_id, conversation_id, project_id=project_id, owner_id=principal_id)
    if created:
        from motet.core.workers.core_events import CONVERSATION_CREATED, publish_core_event

        publish_core_event(CONVERSATION_CREATED, {
            "conversation_id": conversation_id, "principal_id": principal_id, "project_id": project_id,
            "agent_id": entry.get("agent_id"),
            "surface_id": entry.get("surface_id"), "parent_conversation_id": entry.get("parent_conversation_id"),
        }, tenant_id=tenant_id, source="conversation_registry")


def record_started_sync(project_id: str, tenant_id: str, principal_id: str, conversation_id: str, offer_id: str,
                        started_id: str) -> None:
    """Note on a conversation's row that its card ``offer_id`` created ``started_id``."""
    entry = _get_entry_sync(project_id, tenant_id, principal_id, conversation_id)
    if entry is None:
        return
    started = dict(entry.get("started") or {})
    if started.get(offer_id) == started_id:
        return
    started[offer_id] = started_id
    entry["started"] = started
    _put_entry_sync(project_id, tenant_id, principal_id, entry)


def set_memory_extraction_sync(
    project_id: str,
    tenant_id: str,
    principal_id: str,
    conversation_id: str,
    enabled: bool,
    *,
    create: bool = False,
    agent_id: Optional[str] = None,
    surface_id: Optional[str] = None,
    title: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Turn fact extraction off (``enabled=False``, "don't remember this chat") or on for one conversation.

    Returns the updated row, or None when the principal has no such
    conversation. With ``create``, turning it off for a conversation not
    registered yet (a new chat before its first turn) registers it first;
    turning it on needs no row. The flag is stored only while it is off.
    The caller authorizes the conversation (ownership) first.
    """
    entry = _get_entry_sync(project_id, tenant_id, principal_id, conversation_id)
    if entry is None and create and not enabled:
        register_or_touch_conversation_sync(project_id, tenant_id, principal_id, conversation_id, title=title,
                                            agent_id=agent_id, surface_id=surface_id)
        entry = _get_entry_sync(project_id, tenant_id, principal_id, conversation_id)
    if entry is None:
        return None
    if enabled:
        entry.pop("memory_extraction", None)
    else:
        entry["memory_extraction"] = False
    _put_entry_sync(project_id, tenant_id, principal_id, entry)
    logger.info("conversation_memory_extraction_set", conversation_id=conversation_id, tenant_id=tenant_id,
                project_id=project_id, enabled=enabled)
    return entry


def memory_extraction_enabled_sync(
    project_id: str,
    tenant_id: str,
    principal_id: str,
    conversation_id: str,
) -> bool:
    """False when the person turned fact extraction off for this conversation; True otherwise.

    Raises when the registry cannot be read: a failed read is not "on".
    """
    entry = _get_entry_sync(project_id, tenant_id, principal_id, conversation_id)
    return not (entry is not None and entry.get("memory_extraction") is False)


def remove_conversation_sync(
    project_id: str,
    tenant_id: str,
    principal_id: str,
    conversation_id: str,
) -> bool:
    """Sync version: remove a conversation from the registry."""
    return _remove_entry_sync(project_id, tenant_id, principal_id, conversation_id)


#: Cap when walking registry descendants (cycle / corrupt parent pointers).
_MAX_REGISTRY_DESCENDANT_DEPTH = 16


def list_descendant_conversations_from_registry_sync(
    project_id: str,
    tenant_id: str,
    principal_id: str,
    conversation_id: str,
) -> List[str]:
    """
    Descendant conversation ids from registry ``parent_conversation_id`` rows.

    The registry row is durable, so this walk still finds children after the
    lineage index TTL has expired. Does not include ``conversation_id``
    itself. Best-effort: returns [] on failure or when nothing points here.
    """
    cid = (conversation_id or "").strip()
    if not cid:
        return []
    try:
        convs = _load_entries_sync(project_id, tenant_id, principal_id)
    except Exception as e:
        logger.warning(
            "conversation_registry_descendants_failed",
            conversation_id=cid,
            error=str(e),
        )
        return []
    children_by_parent: Dict[str, List[str]] = {}
    for row in convs:
        if not isinstance(row, dict):
            continue
        child_id = str(row.get("id") or "").strip()
        parent_id = str(row.get("parent_conversation_id") or "").strip()
        if child_id and parent_id:
            children_by_parent.setdefault(parent_id, []).append(child_id)
    seen: set[str] = set()
    out: List[str] = []
    queue: List[tuple[str, int]] = [(cid, 0)]
    while queue:
        current, depth = queue.pop(0)
        if depth >= _MAX_REGISTRY_DESCENDANT_DEPTH:
            continue
        for child_id in children_by_parent.get(current, []):
            if child_id == cid or child_id in seen:
                continue
            seen.add(child_id)
            out.append(child_id)
            queue.append((child_id, depth + 1))
    return sorted(out)


def get_conversation_sync(
    project_id: str,
    tenant_id: str,
    principal_id: str,
    conversation_id: str,
) -> Optional[Dict[str, Any]]:
    """Return one registry row, or None. Unfiltered by agent or surface."""
    cid = (conversation_id or "").strip()
    if not cid:
        return None
    try:
        return _get_entry_sync(project_id, tenant_id, principal_id, cid)
    except Exception as e:
        logger.warning(
            "conversation_registry_get_failed",
            conversation_id=cid,
            error=str(e),
        )
        return None
