"""
Motet - A person's own workspaces: the records, and which conversations they are attached to

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    A person's own workspace is a conversation workspace (the ``code``
    stack, ``/scratch`` on its own volume) that belongs to one person
    instead of one conversation, so a repository, installed packages and a
    build cache carry over from one conversation to the next. Its record is
    its own, outside any conversation: one hash per tenant
    (``{T}:workspace:own``), the workspace id to a JSON value with its
    owner, project, name (sealed under the owner), image stack, size class,
    the days it is kept unused (``retire_after_days``), whether it is the
    owner's default for new conversations, and when it was made and last
    used by its owner (attached, reset, edited).

    A conversation **attached** to one runs ``core.code_shell``, the code
    file tools and the code process and preview tools in it instead of its
    own conversation workspace: ``{T}:workspace:attached``, the
    conversation id to the workspace id. Only the person writes an
    attachment (the API, as themselves, for a conversation and a workspace
    they own); no tool call or agent config does, and the model never
    names a workspace. A call reads the attachment and checks the record's
    owner against the call's principal every time (``resolve_attached``).

    The workspace's seat is keyed on its id (``own:<id>`` in the
    conversation slot of ``workspace_names``), so its volume is the
    record's and no conversation's. Deleting the record (its owner, or the
    idle pass past its ``retire_after_days`` unused) detaches every
    conversation and discards the seat and volume; an ensure for a record
    that is gone is refused. Skill workspaces stay per conversation.

    Both hashes are tenants' live data: each write is logged through
    ``change_log`` (family ``workspace``) on the same transaction, so a
    Valkey that lost them gets them back from ``records.kv``.

Dependencies:
    - motet.core.distributed.redis_manager: the portal-aware client (the
      API writes as the person, a worker reads at a call, the platform
      reads at an ensure and in the idle pass)
    - motet.core.records.change_log: each write logged with it
    - motet.core.security.encrypted_payload_store: the name, sealed under its owner
    - motet.core.tenancy.tenant_domains: the tenant admin's maximum for ``retire_after_days``

Usage:
    from motet.core.distributed.seats import own_workspaces as own

    ws = own.create("acme", project_id="default", owner_id="user:alice", name="my-app")
    own.attach("acme", "conv-1", ws, principal_id="user:alice", project_id="default")
    own.resolve_attached("acme", "conv-1", principal_id="user:alice")   # ws.id, or None
    own.list_owned("acme", project_id="default", owner_id="user:alice")
    own.delete("acme", ws.id)                                           # the seat is the caller's to discard

Notes:
    - Ids are ``ws_`` and 16 lowercase hex digits (``WORKSPACE_ID_RE``).
    - ``retire_after_days`` is 1 to the tenant's maximum (its admin's,
      ``workspace_retire_max_days``, else ``MOTET_OWN_WORKSPACE_RETIRE_MAX_DAYS``,
      365); ``DEFAULT_RETIRE_AFTER_DAYS`` (90) when the owner names none.
    - Last use is the latest of ``used_at`` and the seat's last call
      (``workspace_usage``), so a call needs no write here.
    - At most one workspace per owner and project is the default; marking
      one clears the others.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import asdict, dataclass, replace
from typing import Any, Dict, Iterable, List, Optional

import structlog

logger = structlog.get_logger(__name__)

OWN_LOGICAL = "workspace:own"
ATTACHED_LOGICAL = "workspace:attached"
CHANGE_FAMILY = "workspace"
NAME_CONTEXT = "own_workspace_name"
WORKSPACE_ID_RE = re.compile(r"^ws_[0-9a-f]{16}$")
NAME_MAX = 64
DEFAULT_RETIRE_AFTER_DAYS = 90
DEFAULT_RETIRE_MAX_DAYS = 365
OWN_WORKSPACE_STACK = "code"
OWN_WORKSPACE_CLASSES = ("small", "medium", "large")
DAY_S = 86400


class OwnWorkspaceRefused(ValueError):
    """A request about a person's own workspace that cannot be done; the message is the cause."""


@dataclass(frozen=True)
class OwnWorkspace:
    """One person's own workspace record."""

    id: str
    owner_id: str
    project_id: str
    size_class: str
    retire_after_days: int
    created_at: float
    used_at: float
    image_stack: str = OWN_WORKSPACE_STACK
    default: bool = False
    name_sealed: str = ""

    def last_used_at(self, last_call_at: Optional[float] = None) -> float:
        """The latest of its owner's last use and its seat's last call."""
        return max(self.used_at, float(last_call_at or 0.0))

    def retires_at(self, last_call_at: Optional[float] = None) -> float:
        """When the idle pass deletes it, files included, if nothing uses it before then."""
        return self.last_used_at(last_call_at) + self.retire_after_days * DAY_S


def _client() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client("own_workspaces")


def _key(tenant_id: str, logical: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, logical)


def _tid(tenant_id: str) -> str:
    from motet.core.distributed.tenant_keys import normalize_tenant_id

    return normalize_tenant_id(tenant_id)


def _name_binding(tenant_id: str, ws: OwnWorkspace) -> tuple:
    from motet.core.security.encrypted_payload_store import IsolationContext

    return (f"{OWN_LOGICAL}:{ws.id}",
            IsolationContext(tenant_id=tenant_id, project_id=ws.project_id, principal_id=ws.owner_id))


def _name_store() -> Any:
    from motet.core.security.encrypted_payload_store import get_sync_encrypted_payload_store

    return get_sync_encrypted_payload_store("own_workspaces")


def _seal_name(tenant_id: str, ws: OwnWorkspace, name: str) -> str:
    key, isolation = _name_binding(tenant_id, ws)
    return str(_name_store().seal_json(key=key, payload=name, isolation=isolation, context=NAME_CONTEXT)["_envelope"])


def open_name(tenant_id: str, ws: OwnWorkspace) -> Optional[str]:
    """The workspace's name, opened as its owner; None when it cannot be read."""
    from motet.core.security.record_errors import RecordUnreadable

    if not ws.name_sealed:
        return None
    key, isolation = _name_binding(tenant_id, ws)
    try:
        return str(_name_store().decrypt_json(
            key=key, data={"_envelope": ws.name_sealed, "tenant_id": tenant_id, "project_id": ws.project_id,
                           "principal_id": ws.owner_id},
            isolation=isolation, context=NAME_CONTEXT))
    except RecordUnreadable:
        logger.warning("own_workspace_name_unreadable", tenant_id=tenant_id, workspace_id=ws.id)
        return None


def _parse(raw: Any) -> Optional[OwnWorkspace]:
    from motet.core.utils.redis_decode import redis_text

    try:
        row = json.loads(redis_text(raw))
        return OwnWorkspace(
            id=str(row["id"]), owner_id=str(row["owner_id"]), project_id=str(row["project_id"]),
            size_class=str(row["size_class"]), retire_after_days=int(row["retire_after_days"]),
            created_at=float(row["created_at"]), used_at=float(row["used_at"]),
            image_stack=str(row.get("image_stack") or OWN_WORKSPACE_STACK), default=bool(row.get("default")),
            name_sealed=str(row.get("name_sealed") or ""),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _put(pipe: Any, tenant_id: str, ws: OwnWorkspace) -> None:
    from motet.core.records import change_log

    value = json.dumps(asdict(ws), separators=(",", ":"))
    pipe.hset(_key(tenant_id, OWN_LOGICAL), ws.id, value)
    change_log.put_field(pipe, tenant_id, OWN_LOGICAL, ws.id, value, family=CHANGE_FAMILY)


def _drop_field(pipe: Any, tenant_id: str, logical: str, field: str) -> None:
    from motet.core.records import change_log

    pipe.hdel(_key(tenant_id, logical), field)
    change_log.delete(pipe, tenant_id, logical, family=CHANGE_FAMILY, member=field, kind=change_log.KIND_FIELD)


def retire_max_days(tenant_id: str) -> int:
    """The most days a workspace of this tenant may be kept unused: its admin's maximum, else the platform's."""
    from motet.core.tenancy.tenant_domains import effective_own_workspace_retire_max_days, get_tenant_domain

    return effective_own_workspace_retire_max_days(get_tenant_domain(_tid(tenant_id)))


def _checked_days(tenant_id: str, days: Optional[int]) -> int:
    most = retire_max_days(tenant_id)
    value = min(DEFAULT_RETIRE_AFTER_DAYS, most) if days is None else int(days)
    if not 1 <= value <= most:
        raise OwnWorkspaceRefused(f"a workspace is kept unused between 1 and {most} days in this organization")
    return value


def _checked_name(name: str) -> str:
    text = (name or "").strip()
    if not text or len(text) > NAME_MAX:
        raise OwnWorkspaceRefused(f"a workspace's name is 1 to {NAME_MAX} characters")
    return text


def all_workspaces(tenant_id: str) -> Dict[str, OwnWorkspace]:
    """Every own workspace of the tenant by id. Raises when the hash cannot be read."""
    from motet.core.utils.redis_decode import redis_text

    found: Dict[str, OwnWorkspace] = {}
    for field, raw in (_client().hgetall(_key(_tid(tenant_id), OWN_LOGICAL)) or {}).items():
        ws = _parse(raw)
        if ws is not None and ws.id == redis_text(field):
            found[ws.id] = ws
    return found


def get(tenant_id: str, workspace_id: str) -> Optional[OwnWorkspace]:
    """One record; None for an id the tenant has no workspace for (or not a workspace id)."""
    if not WORKSPACE_ID_RE.match(workspace_id or ""):
        return None
    raw = _client().hget(_key(_tid(tenant_id), OWN_LOGICAL), workspace_id)
    return _parse(raw) if raw is not None else None


def owned(tenant_id: str, workspace_id: str, *, project_id: str, owner_id: str) -> Optional[OwnWorkspace]:
    """The record when it is this person's in this project; None otherwise (another's looks like none)."""
    ws = get(tenant_id, workspace_id)
    if ws is None or ws.owner_id != owner_id or ws.project_id != project_id:
        return None
    return ws


def list_owned(tenant_id: str, *, project_id: str, owner_id: str) -> List[OwnWorkspace]:
    """This person's workspaces in this project, oldest first."""
    rows = [w for w in all_workspaces(tenant_id).values() if w.owner_id == owner_id and w.project_id == project_id]
    return sorted(rows, key=lambda w: (w.created_at, w.id))


def create(
    tenant_id: str, *, project_id: str, owner_id: str, name: str, size_class: str = "medium",
    retire_after_days: Optional[int] = None, default: bool = False, now: Optional[float] = None,
) -> OwnWorkspace:
    """A new workspace record for this person (its seat is made at its first call). The caller checks the storage."""
    tid = _tid(tenant_id)
    if not owner_id or not project_id:
        raise OwnWorkspaceRefused("a workspace belongs to a person in a project")
    if size_class not in OWN_WORKSPACE_CLASSES:
        raise OwnWorkspaceRefused(f"a workspace's size is one of {', '.join(OWN_WORKSPACE_CLASSES)}")
    at = time.time() if now is None else float(now)
    ws = OwnWorkspace(id=f"ws_{secrets.token_hex(8)}", owner_id=owner_id, project_id=project_id,
                      size_class=size_class, retire_after_days=_checked_days(tid, retire_after_days),
                      created_at=at, used_at=at, default=bool(default))
    ws = replace(ws, name_sealed=_seal_name(tid, ws, _checked_name(name)))
    _write(tid, ws)
    logger.info("own_workspace_created", tenant_id=tid, workspace_id=ws.id, project_id=project_id,
                size_class=size_class, retire_after_days=ws.retire_after_days, default=ws.default)
    return ws


def update(
    tenant_id: str, ws: OwnWorkspace, *, name: Optional[str] = None, retire_after_days: Optional[int] = None,
    default: Optional[bool] = None, now: Optional[float] = None,
) -> OwnWorkspace:
    """Its owner's change of name, days kept unused, or default; counts as a use."""
    tid = _tid(tenant_id)
    changed = replace(ws, used_at=time.time() if now is None else float(now))
    if name is not None:
        changed = replace(changed, name_sealed=_seal_name(tid, changed, _checked_name(name)))
    if retire_after_days is not None:
        changed = replace(changed, retire_after_days=_checked_days(tid, retire_after_days))
    if default is not None:
        changed = replace(changed, default=bool(default))
    _write(tid, changed)
    return changed


def touch(tenant_id: str, ws: OwnWorkspace, *, now: Optional[float] = None) -> OwnWorkspace:
    """Its owner used it (attached it, reset it): its unused days start again."""
    changed = replace(ws, used_at=time.time() if now is None else float(now))
    _write(_tid(tenant_id), changed)
    return changed


def _write(tid: str, ws: OwnWorkspace) -> None:
    """Write one record; a default clears the owner's other defaults in the same transaction."""
    others = [w for w in all_workspaces(tid).values()
              if ws.default and w.id != ws.id and w.default and w.owner_id == ws.owner_id and w.project_id == ws.project_id]
    pipe = _client().pipeline()
    _put(pipe, tid, ws)
    for other in others:
        _put(pipe, tid, replace(other, default=False))
    pipe.execute()


def delete(tenant_id: str, workspace_id: str) -> List[str]:
    """Remove the record and every attachment to it; the conversations it was attached to. The seat is the caller's.

    What its owner allowed the agent's own code to use in it goes too
    (its Lockbox use records); a failure there is logged and the delete
    stands, since a record of a workspace that is gone allows nothing.
    """
    tid = _tid(tenant_id)
    detached = [cid for cid, wid in attachments(tid).items() if wid == workspace_id]
    pipe = _client().pipeline()
    _drop_field(pipe, tid, OWN_LOGICAL, workspace_id)
    for cid in detached:
        _drop_field(pipe, tid, ATTACHED_LOGICAL, cid)
    pipe.execute()
    logger.info("own_workspace_deleted", tenant_id=tid, workspace_id=workspace_id, detached=len(detached))
    from motet.core.security.lockbox_uses import forget_consumers, workspace_consumer

    try:
        forget_consumers(tid, [workspace_consumer(workspace_id)])
    except Exception as exc:
        logger.error("own_workspace_uses_not_forgotten", tenant_id=tid, workspace_id=workspace_id,
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
    return detached


# --- attachments ---


def attachments(tenant_id: str) -> Dict[str, str]:
    """Every attachment of the tenant: conversation id to workspace id. Raises when the hash cannot be read."""
    from motet.core.utils.redis_decode import redis_text

    return {redis_text(c): redis_text(w)
            for c, w in (_client().hgetall(_key(_tid(tenant_id), ATTACHED_LOGICAL)) or {}).items()}


def attached_id(tenant_id: str, conversation_id: str) -> str:
    """The workspace attached to this conversation; "" for none."""
    from motet.core.utils.redis_decode import redis_text

    if not conversation_id:
        return ""
    raw = _client().hget(_key(_tid(tenant_id), ATTACHED_LOGICAL), conversation_id)
    return redis_text(raw) if raw is not None else ""


def attach(tenant_id: str, conversation_id: str, ws: OwnWorkspace, *, principal_id: str, project_id: str) -> OwnWorkspace:
    """Attach the person's workspace to their conversation (the caller checked the conversation is theirs)."""
    from motet.core.records import change_log

    tid = _tid(tenant_id)
    if ws.owner_id != principal_id or ws.project_id != project_id:
        raise OwnWorkspaceRefused("only its owner attaches a workspace, to a conversation of theirs in its project")
    touched = replace(ws, used_at=time.time())
    pipe = _client().pipeline()
    pipe.hset(_key(tid, ATTACHED_LOGICAL), conversation_id, ws.id)
    change_log.put_field(pipe, tid, ATTACHED_LOGICAL, conversation_id, ws.id, family=CHANGE_FAMILY)
    _put(pipe, tid, touched)
    pipe.execute()
    logger.info("own_workspace_attached", tenant_id=tid, workspace_id=ws.id, conversation_id=conversation_id)
    return touched


def detach(tenant_id: str, conversation_ids: Iterable[str]) -> None:
    """Detach these conversations from whatever workspace they have (a person's detach, or deleted conversations)."""
    tid = _tid(tenant_id)
    ids = sorted({str(c) for c in conversation_ids if c})
    if not ids:
        return
    pipe = _client().pipeline()
    for cid in ids:
        _drop_field(pipe, tid, ATTACHED_LOGICAL, cid)
    pipe.execute()


def resolve_attached(tenant_id: str, conversation_id: str, *, principal_id: Optional[str]) -> Optional[str]:
    """The person's workspace a call in this conversation runs in; None when none is attached.

    Read on every call, never from the model. A workspace whose record is
    gone, or whose owner is not the call's principal, refuses the call
    with the cause rather than run it anywhere else.
    """
    workspace_id = attached_id(tenant_id, conversation_id)
    if not workspace_id:
        return None
    ws = get(tenant_id, workspace_id)
    if ws is None:
        raise OwnWorkspaceRefused(
            "the workspace attached to this conversation was deleted; attach another one or detach it in Chat Explorer")
    if not principal_id or ws.owner_id != principal_id:
        raise OwnWorkspaceRefused("the workspace attached to this conversation is not this call's person's")
    return ws.id


def default_for(tenant_id: str, *, project_id: str, owner_id: str) -> Optional[OwnWorkspace]:
    """The person's default workspace for new conversations in this project; None for none."""
    return next((w for w in list_owned(tenant_id, project_id=project_id, owner_id=owner_id) if w.default), None)


def attach_default(tenant_id: str, conversation_id: str, *, project_id: str, owner_id: str) -> Optional[str]:
    """Attach the person's default workspace to their new conversation; its id, or None. Logged, never raised."""
    try:
        ws = default_for(tenant_id, project_id=project_id, owner_id=owner_id)
        if ws is None:
            return None
        attach(tenant_id, conversation_id, ws, principal_id=owner_id, project_id=project_id)
        return ws.id
    except Exception as exc:  # the conversation stands; it runs in its own workspace until the person attaches one
        logger.error("own_workspace_default_not_attached", tenant_id=tenant_id, conversation_id=conversation_id,
                     error=str(exc), error_type=type(exc).__name__)
        return None


def attached_conversations(tenant_id: str, workspace_id: str) -> List[str]:
    """The conversations this workspace is attached to."""
    return sorted(cid for cid, wid in attachments(tenant_id).items() if wid == workspace_id)


def seat_id(tenant_id: str, workspace_id: str) -> str:
    """The seat id the workspace's seat takes (``own:<id>`` in the conversation slot)."""
    from motet.core.distributed.seats.tenant import workspace_names

    return workspace_names(tenant_id=tenant_id, conversation_id="", bundle_id="", skill_name="",
                           workspace_id=workspace_id)["seat_id"]


def expired(tenant_id: str, *, last_calls: Dict[str, float], now: Optional[float] = None) -> List[OwnWorkspace]:
    """The tenant's workspaces past their unused days (``last_calls``: workspace id to its seat's last call)."""
    at = time.time() if now is None else float(now)
    return [w for w in all_workspaces(tenant_id).values() if at >= w.retires_at(last_calls.get(w.id))]


__all__ = [
    "ATTACHED_LOGICAL", "DEFAULT_RETIRE_AFTER_DAYS", "DEFAULT_RETIRE_MAX_DAYS", "OWN_LOGICAL", "OWN_WORKSPACE_CLASSES",
    "OWN_WORKSPACE_STACK", "OwnWorkspace", "OwnWorkspaceRefused", "WORKSPACE_ID_RE", "all_workspaces", "attach",
    "attach_default", "attached_conversations", "attached_id", "attachments", "create", "default_for", "delete",
    "detach", "expired", "get", "list_owned", "open_name", "owned", "resolve_attached", "retire_max_days", "seat_id",
    "touch", "update",
]
