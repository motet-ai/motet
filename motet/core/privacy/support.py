"""
Motet - Send to support: a person shares turns of a conversation with their organization's admins

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    The consent path of ADR-0193 decision 6, with the organization's own
    admins as support. A person picks a turn of one of their conversations
    and shares it, the turns up to it, or the whole conversation, with the
    files those turns used that they tick, and a message. The share is a
    ``support_share`` grant from the person: it names exactly the shared
    turns (``conversation:<id>@<turn>``, a turn by its user message's time)
    and files (``file:<id>``), so it opens those and nothing else. It is a
    snapshot: turns added later are never in it, and deleting the
    conversation or the files takes them out of it.

    Any admin of the organization sees the request in its queue (who,
    when, how many turns and files, the message); the first one who opens
    it becomes its holder (``claim``), and only the holder reads it,
    through the one access check on the ``support_share`` basis, under
    either setting (the person chose to share). The person withdraws it
    (``withdraw``), an admin closes it (``close``), or it ends after
    ``SUPPORT_DAYS``. Sharing, picking up, withdrawing and closing each
    write an Audit row first; every read is an access row.

Dependencies:
    - motet.core.privacy.grants: the grant record
    - motet.core.audit.events: the rows (``record_api_action``, strict)

Usage:
    from motet.core.privacy.support import share_turns, turns_of

    turns = turns_of(history)
    request = share_turns(tenant_id="acme", project_id="default", person_id="ada", conversation_id="c1",
                          turns=turns, turn_at=turns[-1].at, scope="upto", file_ids=[], message="It failed")

Notes:
    - A turn is a user message and the replies after it, until the next
      user message; replies before the first user message belong to the
      first turn.
    - The files a turn used are its user message's attachments, its
      replies' media and the files its replies cite.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Sequence

import structlog

from motet.core.privacy.grants import Grant, GrantKind, get_grant_record

logger = structlog.get_logger(__name__)

SUPPORT_DAYS = 30
MESSAGE_MAX_CHARS = 2000
SCOPES = ("turn", "upto", "all")
SUPPORT_SHARED = "support.shared"
SUPPORT_CLAIMED = "support.claimed"
SUPPORT_WITHDRAWN = "support.withdrawn"
SUPPORT_CLOSED = "support.closed"
#: The access row of a holder's read of a request.
SUPPORT_READ_ACTION = "api.support_read"


class SupportErrorCode(str, Enum):
    INVALID = "invalid"
    NOT_FOUND = "not_found"
    NOT_OPEN = "not_open"
    NOT_HOLDER = "not_holder"


class SupportError(Exception):
    """A support change or read that is not allowed; ``code`` is the public reason."""

    def __init__(self, code: SupportErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Turn:
    """One turn of a conversation: its user message's time, its history items, the files it used."""

    at: str
    items: List[Dict[str, Any]] = field(default_factory=list)
    file_ids: List[str] = field(default_factory=list)


def _files_of(item: Dict[str, Any]) -> List[str]:
    found: List[str] = []
    for key in ("attachments", "media", "citations"):
        for entry in item.get(key) or []:
            artifact_id = str((entry or {}).get("artifact_id") or "") if isinstance(entry, dict) else ""
            if artifact_id and artifact_id not in found:
                found.append(artifact_id)
    return found


def turns_of(history: Iterable[Dict[str, Any]]) -> List[Turn]:
    """The conversation's turns, oldest first, from its history items (``role``, ``created_at``, ...)."""
    turns: List[Turn] = []
    pending: List[Dict[str, Any]] = []
    for item in history:
        if item.get("role") == "user" and not item.get("inbox"):  # a message sent while a turn ran is part of it
            turns.append(Turn(at=str(item.get("created_at") or ""), items=[item]))
            if pending and len(turns) == 1:
                turns[0].items[:0] = pending
                pending = []
        elif turns:
            turns[-1].items.append(item)
        else:
            pending.append(item)
    out = []
    for turn in turns:
        files: List[str] = []
        for item in turn.items:
            files += [f for f in _files_of(item) if f not in files]
        out.append(replace(turn, file_ids=files))
    return out


def selected_turns(turns: Sequence[Turn], *, turn_at: str, scope: str) -> List[Turn]:
    """The turns a share covers: the one at ``turn_at``, those up to it, or all."""
    if scope not in SCOPES:
        raise SupportError(SupportErrorCode.INVALID, "Share this turn, the turns up to it, or the whole conversation")
    if scope == "all":
        return list(turns)
    index = next((i for i, t in enumerate(turns) if t.at == turn_at), None)
    if index is None:
        raise SupportError(SupportErrorCode.NOT_FOUND, "That turn is not in the conversation")
    return [turns[index]] if scope == "turn" else list(turns[: index + 1])


def turn_ref(conversation_id: str, at: str) -> str:
    return f"conversation:{conversation_id}@{at}"


def file_ref(artifact_id: str) -> str:
    return f"file:{artifact_id}"


def shared_turn_times(request: Grant, conversation_id: str) -> List[str]:
    """The times of the turns a request shares."""
    prefix = f"conversation:{conversation_id}@"
    return [ref[len(prefix):] for ref in request.items if ref.startswith(prefix)]


def shared_file_ids(request: Grant) -> List[str]:
    return [ref[len("file:"):] for ref in request.items if ref.startswith("file:")]


def request_conversation(request: Grant) -> str:
    """The conversation a request shares turns of."""
    for ref in request.items:
        if ref.startswith("conversation:") and "@" in ref:
            return ref[len("conversation:"):].split("@", 1)[0]
    return ""


def _record(action: str, request: Grant, *, actor_id: str) -> None:
    """The request's Audit row; raises when it cannot be written, so the change does not happen."""
    from motet.core.audit.events import record_api_action

    turns = len([r for r in request.items if r.startswith("conversation:")])
    files = len(shared_file_ids(request))
    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": action, "tenant_id": request.tenant_id,
        "project_id": request.project_id or "", "principal_id": actor_id,
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "grant_id": request.grant_id, "subject_id": request.granted_by,
        "detail": f"{turns} turn(s) and {files} file(s) of conversation {request_conversation(request)} "
                  f"({request.name})",
    }, strict=True)
    logger.info("support_recorded", action=action, tenant_id=request.tenant_id, request_id=request.grant_id)


def share_turns(*, tenant_id: str, project_id: str, person_id: str, conversation_id: str, turns: Sequence[Turn],
                turn_at: str, scope: str, file_ids: Sequence[str] = (), message: str = "",
                now: Optional[datetime] = None) -> Grant:
    """The person's support request: a ``support_share`` grant naming the chosen turns and files; its row first.

    ``turns`` are the conversation's turns as the person reads them now; a file must be one those turns used.
    Raises ``SupportError``.
    """
    chosen = selected_turns(turns, turn_at=turn_at, scope=scope)
    if not chosen:
        raise SupportError(SupportErrorCode.INVALID, "There is nothing to share in this conversation yet")
    used = {f for t in chosen for f in t.file_ids}
    files = list(dict.fromkeys(f for f in file_ids if f))
    if any(f not in used for f in files):
        raise SupportError(SupportErrorCode.INVALID, "Only files the shared turns used can be shared")
    note = " ".join((message or "").split())[:MESSAGE_MAX_CHARS]
    moment = now or datetime.now(timezone.utc)
    request_id = str(uuid.uuid4())
    request = Grant(grant_id=request_id, tenant_id=tenant_id, kind=GrantKind.SUPPORT_SHARE, holder_id="",
                    granted_by=person_id, starts_at=moment, ends_at=moment + timedelta(days=SUPPORT_DAYS),
                    case_id=request_id, name=scope, reason=note, project_id=project_id, people=(person_id,),
                    items=tuple([turn_ref(conversation_id, t.at) for t in chosen] + [file_ref(f) for f in files]))
    _record(SUPPORT_SHARED, request, actor_id=person_id)
    get_grant_record().create(request)
    return request


def get_request(tenant_id: str, request_id: str) -> Grant:
    request = get_grant_record().get(tenant_id, request_id)
    if request is None or request.kind is not GrantKind.SUPPORT_SHARE:
        raise SupportError(SupportErrorCode.NOT_FOUND, "Support request not found")
    return request


def claim(tenant_id: str, request_id: str, *, admin_id: str, now: Optional[datetime] = None) -> Grant:
    """The admin picks the request up (the first one to open it holds it); the holder's own pick-up is a no-op."""
    request = get_request(tenant_id, request_id)
    moment = now or datetime.now(timezone.utc)
    if not request.active(moment):
        raise SupportError(SupportErrorCode.NOT_OPEN, "The support request is no longer open")
    if request.holder_id == admin_id:
        return request
    if request.holder_id:
        raise SupportError(SupportErrorCode.NOT_HOLDER, "Another admin has picked up this request")
    held = replace(request, holder_id=admin_id)
    _record(SUPPORT_CLAIMED, held, actor_id=admin_id)
    if not get_grant_record().set_holder(tenant_id, request_id, admin_id):
        raise SupportError(SupportErrorCode.NOT_HOLDER, "Another admin has picked up this request")
    return held


def _end(tenant_id: str, request_id: str, *, actor_id: str, action: str, now: Optional[datetime]) -> Grant:
    request = get_request(tenant_id, request_id)
    moment = now or datetime.now(timezone.utc)
    if not request.active(moment):
        raise SupportError(SupportErrorCode.NOT_OPEN, "The support request is no longer open")
    ended = replace(request, ended_at=moment)
    _record(action, ended, actor_id=actor_id)
    if not get_grant_record().end(tenant_id, request_id, moment):
        raise SupportError(SupportErrorCode.NOT_OPEN, "The support request is no longer open")
    return ended


def withdraw(tenant_id: str, request_id: str, *, person_id: str, now: Optional[datetime] = None) -> Grant:
    """The person takes their share back; nobody reads it after. Only the person who shared it may."""
    if get_request(tenant_id, request_id).granted_by != person_id:
        raise SupportError(SupportErrorCode.NOT_FOUND, "Support request not found")
    return _end(tenant_id, request_id, actor_id=person_id, action=SUPPORT_WITHDRAWN, now=now)


def close(tenant_id: str, request_id: str, *, admin_id: str, now: Optional[datetime] = None) -> Grant:
    """An admin of the organization closes the request (done, or not theirs to handle)."""
    return _end(tenant_id, request_id, actor_id=admin_id, action=SUPPORT_CLOSED, now=now)


def list_requests(tenant_id: str, *, person_id: Optional[str] = None, include_ended: bool = True,
                  now: Optional[datetime] = None) -> List[Grant]:
    """The organization's support requests, newest first (open, then ended in ``SUPPORT_DAYS``); or one person's."""
    moment = now or datetime.now(timezone.utc)
    since = moment - timedelta(days=SUPPORT_DAYS) if include_ended else moment
    requests = get_grant_record().list_kind(tenant_id, GrantKind.SUPPORT_SHARE, ended_since=since)
    return [r for r in requests if person_id is None or r.granted_by == person_id]


__all__ = [
    "MESSAGE_MAX_CHARS", "SCOPES", "SUPPORT_CLAIMED", "SUPPORT_CLOSED", "SUPPORT_DAYS", "SUPPORT_READ_ACTION",
    "SUPPORT_SHARED", "SUPPORT_WITHDRAWN", "SupportError", "SupportErrorCode", "Turn", "claim", "close",
    "file_ref", "get_request", "list_requests", "request_conversation", "selected_turns", "share_turns",
    "shared_file_ids", "shared_turn_times", "turn_ref", "turns_of", "withdraw",
]
