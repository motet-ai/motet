"""
Motet - Conversation Lineage

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-28

Description:
    Isolated conversations use an opaque id plus stored parent and root
    pointers. Used by workflow ``conversation_scope`` and
    ``core.spawn_agents``. Cost rollup
    reads ``root_conversation_id`` from
    the child context (or the parentage hash) — it does not parse the id.
    Conversation clear walks this index so deleting a parent also deletes
    isolated descendants.

    The mint/record helpers here are the contract shared by the workflow
    executor, spawn_agents, and the cost tracking service. Nothing else
    may infer parentage from the conversation id string.

Dependencies:
    - motet.core.distributed.redis_manager: portal_redis_call for the
      parentage hash and parent→children index (sets are not covered by
      store_structured_data helpers); ops await the Taskiq loop when a
      command portal is open

Usage:
    from motet.core.conversations.lineage import (
        mint_isolated_conversation,
        root_conversation_id_of,
        parent_conversation_id_of,
        spawn_parent_conversation_id,
        record_conversation_lineage_sync,
        list_child_conversations_sync,
        list_descendant_conversations_sync,
        forget_conversation_lineage_sync,
    )

    iso = mint_isolated_conversation("api-exec-123", tenant_id="platform")
    # iso.conversation_id == "iso-…"
    # iso.parent_conversation_id == "api-exec-123"
    # iso.root_conversation_id == "api-exec-123"
    # once_id + redis_client: same IsolatedConversation on journal re-entry
    root_conversation_id_of(iso.conversation_id, tenant_id="platform")

    list_child_conversations_sync(tenant_id="platform", conversation_id="api-exec-123")
    list_descendant_conversations_sync(tenant_id="platform", conversation_id="api-exec-123")

Notes:
    - Child ids do not encode the parent. Re-running an isolated step mints
      a new conversation (no suffix collision) unless ``once_id`` is set,
      in which case the first mint is reused on journal re-entry.
    - Root is denormalized on mint so cost events do not walk Redis.
    - Nested isolation uses the parent's stored root when present.
    - The parentage hash also stores the child's ``kind``
      (``SPAWN_CHILD_KIND`` for a ``core.spawn_agents`` child, a workflow
      kind otherwise). ``spawn_parent_conversation_id`` reads it for the
      workspace a call runs in, and raises ``LineageUnreadable`` when the
      read fails, so a sub-agent is never quietly given a workspace of
      its own.
    - The lineage index and parentage are durable, as conversations are:
      each write and forget is one transaction with its change in the
      tenant's change log. Recording stays best-effort (a failure is logged).
    - Command-path Redis (parentage lookup on memory_store and transcript
      replay) awaits the async client when a portal is open.
"""

from __future__ import annotations

from motet.core.distributed.tenant_keys import normalize_tenant_id
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional
from uuid import uuid4

import structlog

from ..distributed.tenant_keys import tenant_key
from ..records import change_log
from ..utils.redis_decode import normalize_redis_str_mapping

logger = structlog.get_logger(__name__)

LINEAGE_CLIENT_ID = "conversation_lineage"

#: Prefix for minted isolated conversation ids (logs / support).
ISOLATED_ID_PREFIX = "iso-"

#: ``kind`` of a ``core.spawn_agents`` child in its parentage hash.
SPAWN_CHILD_KIND = "spawn"

#: Cap when walking descendants for cascade delete (cycle / corrupt index).
_MAX_DESCENDANT_DEPTH = 16

@dataclass(frozen=True)
class IsolatedConversation:
    """Opaque child conversation plus parent and root pointers."""

    conversation_id: str
    parent_conversation_id: str
    root_conversation_id: str


def _new_isolated_id() -> str:
    return f"{ISOLATED_ID_PREFIX}{uuid4().hex}"


def _logical_lineage_key(conversation_id: str) -> str:
    return f"conv:children:{conversation_id}"


def _lineage_key(tenant_id: str, conversation_id: str) -> str:
    return tenant_key(tenant_id, _logical_lineage_key(conversation_id))


def _logical_parentage_key(conversation_id: str) -> str:
    return f"conv:parentage:{conversation_id}"


def _parentage_key(tenant_id: str, conversation_id: str) -> str:
    return tenant_key(tenant_id, _logical_parentage_key(conversation_id))


def _lineage_call(op: Any) -> Any:
    """Run one lineage Redis op; awaits the Taskiq loop on a command portal."""
    from motet.core.distributed.redis_manager import portal_redis_call

    return portal_redis_call(op, client_id=LINEAGE_CLIENT_ID)


def _read_parentage(cid: str, tid: str) -> Dict[str, str]:
    """The stored parentage hash (parent, root, kind), empty when there is none; raises when it cannot be read."""
    key = _parentage_key(tid, cid)
    return normalize_redis_str_mapping(_lineage_call(lambda client: client.hgetall(key))) or {}


def _parentage_of(conversation_id: str, tenant_id: str) -> Optional[Dict[str, str]]:
    """Load stored parent/root for a conversation, or None."""
    cid = (conversation_id or "").strip()
    tid = normalize_tenant_id(tenant_id)
    if not cid or not tid:
        return None
    try:
        decoded = _read_parentage(cid, tid)
        if not decoded:
            return None
        parent = (decoded.get("parent") or "").strip()
        root = (decoded.get("root") or "").strip()
        if not parent or not root:
            return None
        return {"parent": parent, "root": root}
    except Exception as e:
        logger.warning(
            "conversation_parentage_lookup_failed",
            tenant_id=tid,
            conversation_id=cid,
            error=str(e),
            error_type=type(e).__name__,
        )
        return None


def resolve_root_conversation_id(
    parent_conversation_id: str,
    *,
    tenant_id: Optional[str] = None,
    root_conversation_id: Optional[str] = None,
) -> str:
    """Root for a new child of ``parent`` (explicit, stored, or the parent itself)."""
    explicit = (root_conversation_id or "").strip()
    if explicit:
        return explicit
    parent = (parent_conversation_id or "").strip()
    tid = normalize_tenant_id(tenant_id)
    if parent and tid:
        found = _parentage_of(parent, tid)
        if found:
            return found["root"]
    return parent


def _load_once_isolate(
    redis_client: Any, once_id: str, tenant_id: Optional[str]
) -> Optional[IsolatedConversation]:
    from motet.core.commands.once import load_once_json

    if redis_client is None or not once_id:
        return None
    payload = load_once_json(
        redis_client,
        f"cmd:wf_isolate:{once_id}",
        tenant_id,
        error_label="workflow_isolate_once",
    )
    if not payload or not payload.get("conversation_id"):
        return None
    return IsolatedConversation(
        conversation_id=str(payload["conversation_id"]),
        parent_conversation_id=str(payload.get("parent_conversation_id") or ""),
        root_conversation_id=str(payload.get("root_conversation_id") or ""),
    )


def _store_once_isolate(
    redis_client: Any,
    once_id: str,
    tenant_id: Optional[str],
    iso: IsolatedConversation,
) -> None:
    from motet.core.commands.once import store_once_json

    if redis_client is None or not once_id:
        return
    store_once_json(
        redis_client,
        f"cmd:wf_isolate:{once_id}",
        asdict(iso),
        tenant_id,
        error_label="workflow_isolate_once",
        conversation_id=iso.conversation_id,
    )


def mint_isolated_conversation(
    parent_conversation_id: Optional[str],
    *,
    tenant_id: Optional[str] = None,
    kind: Optional[str] = None,
    root_conversation_id: Optional[str] = None,
    once_id: Optional[str] = None,
    redis_client: Optional[Any] = None,
) -> IsolatedConversation:
    """
    Mint a unique isolated conversation under ``parent``.

    When ``tenant_id`` is set, writes parentage and the children index
    (best-effort). Empty parents get a generated ``workflow-*`` root so the
    child is still attributable.

    ``once_id`` + ``redis_client`` make mint replay-safe: a resumable
    workflow body re-runs this helper on every journal re-entry and must
    get the same isolated id back. Slices of one command never run
    concurrently, so read-then-set is race-free. Omit them when the
    caller is not resumable.
    """
    tid = normalize_tenant_id(tenant_id) or None
    if once_id and redis_client is not None:
        existing = _load_once_isolate(redis_client, once_id, tid)
        if existing is not None:
            return existing

    parent = (parent_conversation_id or "").strip() or f"workflow-{uuid4().hex[:12]}"
    root = resolve_root_conversation_id(
        parent,
        tenant_id=tenant_id,
        root_conversation_id=root_conversation_id,
    )
    child = _new_isolated_id()
    iso = IsolatedConversation(
        conversation_id=child,
        parent_conversation_id=parent,
        root_conversation_id=root,
    )
    if tid:
        record_conversation_lineage_sync(
            tenant_id=tid,
            child_conversation_id=child,
            parent_conversation_id=parent,
            root_conversation_id=root,
            kind=kind,
        )
    if once_id and redis_client is not None:
        _store_once_isolate(redis_client, once_id, tid, iso)
    return iso


def is_child_conversation_id(
    conversation_id: Optional[str],
    *,
    tenant_id: Optional[str] = None,
) -> bool:
    """True when a parentage record exists for this id."""
    cid = (conversation_id or "").strip()
    tid = normalize_tenant_id(tenant_id)
    if not cid or not tid:
        return False
    return _parentage_of(cid, tid) is not None


def root_conversation_id_of(
    conversation_id: Optional[str],
    *,
    tenant_id: Optional[str] = None,
) -> Optional[str]:
    """
    Return the stored root parent, or None when this id is not a child.

    Requires ``tenant_id`` to read the parentage hash.
    """
    cid = (conversation_id or "").strip()
    tid = normalize_tenant_id(tenant_id)
    if not cid or not tid:
        return None
    found = _parentage_of(cid, tid)
    if not found:
        return None
    return found["root"]


def parent_conversation_id_of(
    conversation_id: Optional[str],
    *,
    tenant_id: Optional[str] = None,
) -> Optional[str]:
    """
    Return the stored parent id, or None when this id is not a child.

    Requires ``tenant_id`` to read the parentage hash. Do not infer
    parentage from the conversation id string.
    """
    cid = (conversation_id or "").strip()
    tid = normalize_tenant_id(tenant_id)
    if not cid or not tid:
        return None
    found = _parentage_of(cid, tid)
    if not found:
        return None
    return found["parent"]


class LineageUnreadable(RuntimeError):
    """A conversation's parentage could not be read; the message is the cause."""


def spawn_parent_conversation_id(conversation_id: Optional[str], *, tenant_id: Optional[str]) -> Optional[str]:
    """The parent of a ``core.spawn_agents`` child; None for any other conversation.

    Raises ``LineageUnreadable`` when the parentage hash cannot be read
    (unlike the lookups above, which log and answer None).
    """
    cid = (conversation_id or "").strip()
    tid = normalize_tenant_id(tenant_id)
    if not cid or not tid:
        return None
    try:
        decoded = _read_parentage(cid, tid)
    except Exception as e:
        logger.warning("conversation_parentage_unreadable", tenant_id=tid, conversation_id=cid,
                       error=str(e), error_type=type(e).__name__)
        raise LineageUnreadable(f"the parentage of conversation {cid} could not be read: {e}") from e
    if decoded.get("kind") != SPAWN_CHILD_KIND:
        return None
    return (decoded.get("parent") or "").strip() or None


def record_conversation_lineage_sync(
    *,
    tenant_id: str,
    child_conversation_id: str,
    parent_conversation_id: Optional[str] = None,
    root_conversation_id: Optional[str] = None,
    kind: Optional[str] = None,
) -> Optional[str]:
    """
    Store parent/root pointers and index the child (best-effort).

    Returns the root id when recorded, None when inputs are incomplete
    or the write failed. Never raises.
    """
    tid = normalize_tenant_id(tenant_id)
    child = (child_conversation_id or "").strip()
    parent = (parent_conversation_id or "").strip()
    root = (root_conversation_id or parent).strip()
    if not tid or not child or not parent or not root:
        return None
    try:
        parentage = _parentage_key(tid, child)
        mapping: Dict[str, str] = {"parent": parent, "root": root}
        kind_text = (kind or "").strip()
        if kind_text:
            mapping["kind"] = kind_text
        root_key = _lineage_key(tid, root)
        parent_key = _lineage_key(tid, parent) if parent != root else None

        def _record(client: Any) -> Any:
            pipe = client.pipeline()
            pipe.hset(parentage, mapping=mapping)
            change_log.put_hash(pipe, tid, _logical_parentage_key(child), mapping, family="conversation")
            pipe.sadd(root_key, child)
            change_log.add_member(pipe, tid, _logical_lineage_key(root), child, family="conversation")
            if parent_key is not None:
                pipe.sadd(parent_key, child)
                change_log.add_member(pipe, tid, _logical_lineage_key(parent), child, family="conversation")
            return pipe.execute()

        _lineage_call(_record)
        return root
    except Exception as e:
        logger.warning(
            "conversation_lineage_record_failed",
            tenant_id=tid,
            child_conversation_id=child,
            parent_conversation_id=parent,
            error=str(e),
            error_type=type(e).__name__,
        )
        return None


def list_child_conversations_sync(
    *,
    tenant_id: str,
    conversation_id: str,
) -> List[str]:
    """
    List child conversation ids indexed under a parent or root (sorted).

    Best-effort: returns [] on any failure or when nothing is indexed.
    """
    tid = normalize_tenant_id(tenant_id)
    cid = (conversation_id or "").strip()
    if not tid or not cid:
        return []
    try:
        key = _lineage_key(tid, cid)
        members = _lineage_call(lambda client: client.smembers(key)) or set()
        out: List[str] = []
        for member in members:
            if isinstance(member, (bytes, bytearray)):
                out.append(member.decode("utf-8", errors="replace"))
            else:
                out.append(str(member))
        return sorted(out)
    except Exception as e:
        logger.warning(
            "conversation_lineage_list_failed",
            tenant_id=tid,
            conversation_id=cid,
            error=str(e),
            error_type=type(e).__name__,
        )
        return []


def list_descendant_conversations_sync(
    *,
    tenant_id: str,
    conversation_id: str,
) -> List[str]:
    """
    Isolated descendants of ``conversation_id`` (direct and nested), sorted.

    Walks the children index. Deleting this id should clear these
    conversations too. Does not include ``conversation_id`` itself.
    Best-effort: returns [] on failure or when nothing is indexed.
    """
    tid = normalize_tenant_id(tenant_id)
    cid = (conversation_id or "").strip()
    if not tid or not cid:
        return []
    seen: set[str] = set()
    out: List[str] = []
    queue: List[tuple[str, int]] = [(cid, 0)]
    while queue:
        current, depth = queue.pop(0)
        if depth >= _MAX_DESCENDANT_DEPTH:
            continue
        for child in list_child_conversations_sync(tenant_id=tid, conversation_id=current):
            child_id = (child or "").strip()
            if not child_id or child_id == cid or child_id in seen:
                continue
            seen.add(child_id)
            out.append(child_id)
            queue.append((child_id, depth + 1))
    return sorted(out)


def forget_conversation_lineage_sync(
    *,
    tenant_id: str,
    conversation_id: str,
) -> None:
    """
    Drop parentage and children-index rows for one conversation (best-effort).

    Removes this id from its parent and root sets. Never raises.
    """
    tid = normalize_tenant_id(tenant_id)
    cid = (conversation_id or "").strip()
    if not tid or not cid:
        return
    try:
        found = _parentage_of(cid, tid)
        parentage_key = _parentage_key(tid, cid)
        children_key = _lineage_key(tid, cid)
        children = list_child_conversations_sync(tenant_id=tid, conversation_id=cid)

        def _forget(client: Any) -> Any:
            pipe = client.pipeline()
            pipe.delete(parentage_key)
            change_log.delete(pipe, tid, _logical_parentage_key(cid), family="conversation")
            pipe.delete(children_key)
            for child in children:
                change_log.delete(pipe, tid, _logical_lineage_key(cid), family="conversation", member=child,
                                  kind=change_log.KIND_MEMBER)
            if found:
                parent = found["parent"]
                root = found["root"]
                for holder in dict.fromkeys((parent, root)):
                    pipe.srem(_lineage_key(tid, holder), cid)
                    change_log.delete(pipe, tid, _logical_lineage_key(holder), family="conversation", member=cid,
                                      kind=change_log.KIND_MEMBER)
            return pipe.execute()

        _lineage_call(_forget)
    except Exception as e:
        logger.warning(
            "conversation_lineage_forget_failed",
            tenant_id=tid,
            conversation_id=cid,
            error=str(e),
            error_type=type(e).__name__,
        )


__all__ = [
    "ISOLATED_ID_PREFIX",
    "IsolatedConversation",
    "LineageUnreadable",
    "SPAWN_CHILD_KIND",
    "spawn_parent_conversation_id",
    "mint_isolated_conversation",
    "is_child_conversation_id",
    "root_conversation_id_of",
    "parent_conversation_id_of",
    "resolve_root_conversation_id",
    "record_conversation_lineage_sync",
    "list_child_conversations_sync",
    "list_descendant_conversations_sync",
    "forget_conversation_lineage_sync",
]
