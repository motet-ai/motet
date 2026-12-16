"""
Motet - Workspace tombstones: the conversations of a tenant that were deleted, so their workspaces go too

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    Deleting a conversation discards its workspaces (the conversation
    workspace and each skill's, seat and volume). Before anything is
    discarded, the delete writes a tombstone per conversation here: one
    sorted set per tenant (``{T}:workspace:deleted_conversations``), the
    conversation id scored by when it was deleted. Three readers keep the
    promise when the delete's own discard cannot:

    - ``ensure_workspace_seat`` refuses a workspace for a deleted
      conversation (checked under the seat's lock, so an ensure racing the
      delete either finishes before the discard runs or is refused), and a
      turn still running when its conversation went makes no new one;
    - the idle pass discards any workspace whose conversation has a
      tombstone, whatever its state (``retire_idle_workspaces``), so a
      discard that failed is retried on every pass;
    - the platform's ``discard_conversation_workspaces`` writes them too,
      so a caller that reaches only the platform leaves the same mark.

    A tombstone is kept ``TOMBSTONE_KEEP_S`` (30 days); entries older than
    that are trimmed whenever the set is written. Each tombstone is
    change-logged to ``records.kv`` (family ``workspace``) with that retire
    date, so a rebuilt Valkey gets back every one still within its keep. Conversation ids are
    never reused, so a tombstone never refuses a live conversation.

Dependencies:
    - motet.core.distributed.redis_manager: the portal-aware client (a
      tenant worker writes under its own tenant prefix, the platform reads)
    - motet.core.distributed.tenant_keys: ``tenant_key``
    - motet.core.records.change_log: each tombstone's change, on the same round trip

Usage:
    from motet.core.distributed.seats.workspace_tombstones import (
        deleted_conversations, is_conversation_deleted, mark_conversations_deleted,
    )

    mark_conversations_deleted("acme", ["conv-1", "conv-1-child"])  # raises when it cannot be written
    is_conversation_deleted("acme", "conv-1")                       # True
    deleted_conversations("acme")                                   # {"conv-1", "conv-1-child"}

Notes:
    - ``mark_conversations_deleted`` raises: a delete that could not leave
      its mark would leave workspaces nothing retries.
    - The readers raise too; ``ensure_workspace_seat`` and the idle pass
      decide what an unreadable set means for them.
"""

from __future__ import annotations

import time
from typing import Any, Iterable, Optional, Set

DELETED_LOGICAL = "workspace:deleted_conversations"
TOMBSTONE_KEEP_S = 30 * 86400
# Tombstones are change-logged with the tenant's own workspace records.
CHANGE_FAMILY = "workspace"


def _client() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client("workspace_tombstones")


def tombstone_key(tenant_id: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, DELETED_LOGICAL)


def mark_conversations_deleted(tenant_id: str, conversation_ids: Iterable[str], *, now: Optional[float] = None) -> None:
    """Record these conversations as deleted; trims tombstones past their keep. Raises when it cannot be written."""
    ids = sorted({str(c) for c in conversation_ids if c})
    if not ids:
        return
    at = time.time() if now is None else float(now)
    from motet.core.records import change_log

    key = tombstone_key(tenant_id)
    pipe = _client().pipeline()
    pipe.zadd(key, {cid: at for cid in ids})
    for cid in ids:
        # The record keeps each tombstone until its retire date, so a rebuilt Valkey still refuses and retries.
        change_log.add_zmember(pipe, tenant_id, DELETED_LOGICAL, cid, at, family=CHANGE_FAMILY,
                               expires_at=at + TOMBSTONE_KEEP_S)
    pipe.zremrangebyscore(key, "-inf", at - TOMBSTONE_KEEP_S)
    pipe.expire(key, TOMBSTONE_KEEP_S)
    pipe.execute()


def deleted_conversations(tenant_id: str, *, now: Optional[float] = None) -> Set[str]:
    """The tenant's conversations deleted within the keep."""
    from motet.core.utils.redis_decode import redis_text

    at = time.time() if now is None else float(now)
    members = _client().zrangebyscore(tombstone_key(tenant_id), at - TOMBSTONE_KEEP_S, "+inf")
    return {redis_text(m) for m in members or []}


def is_conversation_deleted(tenant_id: str, conversation_id: str, *, now: Optional[float] = None) -> bool:
    """Whether the conversation was deleted within the keep.

    Raises:
        TenantRecordsNotRestored: the tenant's Valkey lost its tombstones and they are not restored yet;
            no workspace is ensured until they are.
    """
    from motet.core.records.change_log import built_marker_key
    from motet.core.records.tenant_restore import TenantRecordsNotRestored

    if not conversation_id:
        return False
    at = time.time() if now is None else float(now)
    pipe = _client().pipeline(transaction=False)
    pipe.exists(built_marker_key(tenant_id))
    pipe.zscore(tombstone_key(tenant_id), conversation_id)
    whole, score = pipe.execute()
    if not whole:
        raise TenantRecordsNotRestored(f"tenant {tenant_id!r}: its workspace tombstones are not restored yet; retry")
    return score is not None and float(score) >= at - TOMBSTONE_KEEP_S


__all__ = [
    "DELETED_LOGICAL", "TOMBSTONE_KEEP_S", "deleted_conversations", "is_conversation_deleted",
    "mark_conversations_deleted", "tombstone_key",
]
