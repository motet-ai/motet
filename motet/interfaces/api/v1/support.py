"""
Motet - Send to support API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    A person shares turns of one of their conversations with their
    organization's admins, and the admins pick the request up and read
    exactly what was shared.

    GET  /api/v1/support/preview?conversation_id=   the person's view of what
                                                they can share: each turn's
                                                question, the start of its
                                                reply and the files it used
    POST /api/v1/support/requests               the person shares a turn, the
                                                turns up to it, or the whole
                                                conversation, with the files
                                                they tick and a message
    GET  /api/v1/support/requests?mine=true     the person's own requests
    GET  /api/v1/support/requests               the organization's queue
                                                (its admins): who, when, how
                                                many turns and files, the
                                                message, who picked it up
    GET  /api/v1/support/requests/{id}          an admin opens it: the first
                                                to open it holds it, and only
                                                the holder reads the shared
                                                turns and the files' names
    POST /api/v1/support/requests/{id}/withdraw the person takes it back
    POST /api/v1/support/requests/{id}/close    an admin closes it

    The admin side is the organization's own ``tenant-admin``s, acting in
    their own organization: platform staff neither list nor open its
    requests.

    Sharing, picking up, withdrawing and closing write an Audit row first
    (``support.shared``, ``support.claimed``, ``support.withdrawn``,
    ``support.closed``); each read by the holder is an access row
    (``api.support_read``, basis ``support_share``), under either setting:
    the person chose to share. A shared file opens through
    ``POST /api/v1/artifacts/{id}/open`` with no reason: the share covers it.

Dependencies:
    - motet.core.privacy.support: the request (a support_share grant)
    - motet.core.privacy.access: the check and its access row
    - .conversations: reading the conversation as its owner

Usage:
    curl -X POST -H "Authorization: Bearer $TOKEN" -H "X-Project-Id: default" \\
        http://localhost:8000/api/v1/support/requests \\
        -d '{"conversation_id": "c1", "turn_at": "2026-10-25T12:00:00", "scope": "turn", "message": "It failed"}'

Notes:
    - The turns are read when the request is opened, never copied: a later
      turn is not in it, and a deleted conversation or file leaves it.
    - A request ends after 30 days unless withdrawn or closed earlier.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional, TypeVar

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ....core.privacy.grants import Grant
from ....core.privacy.support import (
    MESSAGE_MAX_CHARS, SupportError, SupportErrorCode, claim, close, get_request, list_requests,
    request_conversation, share_turns, shared_file_ids, shared_turn_times, turns_of, withdraw,
)
from ....core.types import Principal
from ..shared.auth import get_current_principal
from ..shared.identity import get_principal_context
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/support", tags=["support"])

T = TypeVar("T")
_STATUS = {SupportErrorCode.INVALID: 422, SupportErrorCode.NOT_FOUND: 404, SupportErrorCode.NOT_OPEN: 409,
           SupportErrorCode.NOT_HOLDER: 409}
_ERRORS: Dict[int | str, Dict[str, str]] = {
    403: {"description": "Not one of the organization's own admins"},
    404: {"description": "No such request, conversation or turn"},
    409: {"description": "The request is no longer open, or another admin picked it up"},
    422: {"description": "Invalid scope, turn or files"},
    503: {"description": "The Audit record, the catalog or the conversation could not be written or read"},
}


class SupportShareRequest(BaseModel):
    """Share turns of one of your conversations with your organization's admins."""

    conversation_id: str = Field(..., description="Your conversation", json_schema_extra={"example": "c1"})
    turn_at: str = Field("", description="The turn's user message time (its created_at); unused for scope all",
                         json_schema_extra={"example": "2026-10-25T12:00:00"})
    scope: Literal["turn", "upto", "all"] = Field("turn", description="This turn, the turns up to it, or all")
    file_ids: List[str] = Field(default_factory=list,
                                description="Files those turns used to share as well (none unless named)")
    message: str = Field("", max_length=MESSAGE_MAX_CHARS, description="What you need help with",
                         json_schema_extra={"example": "The summary left out the March invoices"})


class TurnFile(BaseModel):
    """A file a turn used."""

    artifact_id: str = Field(..., description="The file's artifact id")
    name: str = Field("", description="Its name, as the conversation shows it")


class TurnPreview(BaseModel):
    """One turn as the person sees it before sharing."""

    turn_at: str = Field(..., description="The turn's id: its user message's time")
    question: str = Field("", description="The start of the person's message")
    reply: str = Field("", description="The start of the reply")
    files: List[TurnFile] = Field(default_factory=list, description="Files the turn used")


class SupportPreview(BaseModel):
    """What the person can share of one of their conversations, oldest turn first."""

    conversation_id: str = Field(..., description="The conversation")
    turns: List[TurnPreview] = Field(default_factory=list, description="Its turns, oldest first")


class SupportRequestView(BaseModel):
    """One support request: who shared what, when, and who picked it up."""

    request_id: str = Field(..., description="The request's id (its Audit rows carry it as grant_id)")
    person_id: str = Field(..., description="Who shared it")
    conversation_id: str = Field(..., description="The conversation its turns are from")
    scope: str = Field(..., description="turn, upto or all, as the person chose")
    turn_count: int = Field(..., description="How many turns it shares")
    file_count: int = Field(..., description="How many files it shares")
    message: str = Field("", description="What the person needs help with")
    project_id: Optional[str] = Field(None, description="The conversation's project")
    holder_id: Optional[str] = Field(None, description="The admin who picked it up, once one has")
    created_at: datetime = Field(..., description="When it was shared")
    ends_at: Optional[datetime] = Field(None, description="When it ends unless closed or withdrawn earlier")
    ended_at: Optional[datetime] = Field(None, description="When it was closed or withdrawn")
    open: bool = Field(..., description="Whether it can still be read")
    yours: bool = Field(..., description="Whether the caller shared it (person) or holds it (admin)")


class SupportRequestList(BaseModel):
    """Support requests, newest first."""

    requests: List[SupportRequestView] = Field(default_factory=list, description="Open, then recently ended")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict,
                                                  description="Name and email of each person and holder")


class SharedFile(BaseModel):
    """A file the request shares: open it with POST /api/v1/artifacts/{id}/open."""

    artifact_id: str = Field(..., description="The file's artifact id")
    file: str = Field("", description="Its name, when it is still kept")
    content_type: str = Field("", description="Its content type")
    available: bool = Field(..., description="False when it has been deleted since")


class SupportRequestDetail(BaseModel):
    """What a request shares, for the admin who holds it."""

    request: SupportRequestView = Field(..., description="The request")
    turns: List[List[Dict[str, Any]]] = Field(default_factory=list,
                                             description="The shared turns, oldest first: each its history items")
    files: List[SharedFile] = Field(default_factory=list, description="The shared files")
    missing_turns: int = Field(0, description="Shared turns no longer in the conversation (deleted or changed)")


def _own_admin(principal: Principal) -> str:
    """The caller's own organization when they are its ``tenant-admin``, or HTTP 403 (platform staff included)."""
    from ....core.distributed.tenant_keys import normalize_tenant_id
    from ....core.security.platform_roles import TENANT_ADMIN_ROLE

    tenant_id = normalize_tenant_id(principal.tenant_id)
    if not tenant_id or TENANT_ADMIN_ROLE not in set(principal.roles or []):
        raise HTTPException(status_code=403, detail="Support requests go to the organization's own admins")
    return tenant_id


def _view(request: Grant, caller_id: str) -> SupportRequestView:
    cid = request_conversation(request)
    return SupportRequestView(
        request_id=request.grant_id, person_id=request.granted_by, conversation_id=cid, scope=request.name,
        turn_count=len(shared_turn_times(request, cid)), file_count=len(shared_file_ids(request)),
        message=request.reason, project_id=request.project_id, holder_id=request.holder_id or None,
        created_at=request.starts_at, ends_at=request.ends_at, ended_at=request.ended_at,
        open=request.active(datetime.now(timezone.utc)),
        yours=caller_id in (request.granted_by, request.holder_id))


async def _run(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a support change off the loop; SupportError → its status, anything else → 503."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except SupportError as refused:
        raise HTTPException(status_code=_STATUS[refused.code], detail=refused.message)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("support_change_failed", error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The support request could not be changed right now")


async def _history(conversation_id: str, *, project_id: str, tenant_id: str, owner_id: str,
                   operation: str) -> List[Dict[str, Any]]:
    """The conversation's history items, read as its owner."""
    from .conversations import _conversation_detail

    detail = await _conversation_detail(conversation_id, project_id=project_id, tenant_id=tenant_id,
                                        principal_id=owner_id, operation=operation)
    return [item.model_dump(exclude_none=True) for item in detail.history]


PREVIEW_CHARS = 200


def _names(items: List[Dict[str, Any]]) -> Dict[str, str]:
    names: Dict[str, str] = {}
    for item in items:
        for key in ("attachments", "media", "citations"):
            for entry in item.get(key) or []:
                if isinstance(entry, dict) and entry.get("artifact_id"):
                    label = entry.get("filename") or entry.get("file") or entry.get("title") or ""
                    names.setdefault(str(entry["artifact_id"]), str(label))
    return names


@router.get("/preview", response_model=SupportPreview, summary="Preview what you can share of a conversation",
            responses={200: {"description": "The conversation's turns"}, **_ERRORS})
async def preview(conversation_id: str = Query(..., description="Your conversation"),
                  principal: Principal = Depends(get_current_principal)) -> SupportPreview:
    """Your conversation's turns, as Send to support offers them: the question, the start of the reply and the
    files each turn used. Nothing is shared by reading this."""
    project_id, tenant_id, person_id = get_principal_context(principal)
    history = await _history(conversation_id, project_id=project_id, tenant_id=tenant_id, owner_id=person_id,
                             operation="api.support_preview")
    out: List[TurnPreview] = []
    for turn in turns_of(history):
        names = _names(turn.items)
        question = next((str(i.get("content") or "") for i in turn.items if i.get("role") == "user"), "")
        reply = next((str(i.get("content") or "") for i in turn.items if i.get("role") == "assistant"
                      and str(i.get("content") or "").strip()), "")
        out.append(TurnPreview(turn_at=turn.at, question=question[:PREVIEW_CHARS], reply=reply[:PREVIEW_CHARS],
                               files=[TurnFile(artifact_id=f, name=names.get(f, "")) for f in turn.file_ids]))
    return SupportPreview(conversation_id=conversation_id, turns=out)


@router.post("/requests", response_model=SupportRequestView, summary="Share turns with your organization's admins",
             responses={200: {"description": "The request, shared"}, **_ERRORS})
async def share(body: SupportShareRequest, principal: Principal = Depends(get_current_principal)) -> SupportRequestView:
    """Share a turn of your conversation, the turns up to it, or all of it, with the files you name; written to
    Audit first. Your organization's admins read exactly that until you withdraw it or they close it."""
    project_id, tenant_id, person_id = get_principal_context(principal)
    history = await _history(body.conversation_id, project_id=project_id, tenant_id=tenant_id, owner_id=person_id,
                             operation="api.support_share")
    request = await _run(share_turns, tenant_id=tenant_id, project_id=project_id, person_id=person_id,
                         conversation_id=body.conversation_id, turns=turns_of(history), turn_at=body.turn_at,
                         scope=body.scope, file_ids=body.file_ids, message=body.message)
    return _view(request, person_id)


@router.get("/requests", response_model=SupportRequestList, summary="List support requests",
            responses={200: {"description": "The requests"}, **_ERRORS})
async def list_support_requests(
    mine: bool = Query(False, description="Only the requests you shared"),
    principal: Principal = Depends(get_current_principal),
) -> SupportRequestList:
    """The organization's queue for its admins; with ``mine``, the caller's own requests."""
    if mine:
        _project, tenant_id, person_id = get_principal_context(principal)
        requests = await _run(list_requests, tenant_id, person_id=person_id)
    else:
        tenant_id = _own_admin(principal)
        requests = await _run(list_requests, tenant_id)
    ids = {r.granted_by for r in requests} | {r.holder_id for r in requests if r.holder_id}
    names = await resolve_principals([tenant_id], ids)
    return SupportRequestList(requests=[_view(r, principal.id) for r in requests], principals=names)


def _read(principal: Principal, request: Grant, conversation_id: str) -> None:
    """The holder's read through the check (support_share basis), its access row written first."""
    from ....core.privacy.access import Item, ItemKind, Reader, content_access, record_access
    from ....core.privacy.grants import get_grant_record
    from ....core.tenancy.tenant_registry import TenantRegistry

    reader = Reader(principal_id=principal.id, project_id=request.project_id, admin=True)
    setting = TenantRegistry().get_tenant(request.tenant_id).admin_data_access
    grants = get_grant_record().active_for(request.tenant_id, principal.id)
    times = shared_turn_times(request, conversation_id)
    item = Item(ItemKind.CONVERSATION, f"{conversation_id}@{times[0]}", request.granted_by, request.tenant_id,
                request.project_id or "")
    access = content_access(reader, item, setting=setting, grants=grants)
    record_access(access, reader, Item(ItemKind.CONVERSATION, conversation_id, request.granted_by, request.tenant_id,
                                       request.project_id or ""), action="api.support_read")


def _files(request: Grant) -> List[SharedFile]:
    from ....core.artifacts import get_artifact_store
    from ....core.artifacts.project_files import project_metadata

    store = get_artifact_store()
    out: List[SharedFile] = []
    for artifact_id in shared_file_ids(request):
        meta = project_metadata(store, artifact_id, tenant_id=request.tenant_id, project_id=request.project_id or "")
        if meta is None or str(meta.principal_id or "") != request.granted_by:
            out.append(SharedFile(artifact_id=artifact_id, file="", content_type="", available=False))
            continue
        bag = meta.metadata or {}
        out.append(SharedFile(artifact_id=artifact_id, file=str(bag.get("filename") or artifact_id),
                              content_type=meta.content_type, available=True))
    return out


@router.get("/requests/{request_id}", response_model=SupportRequestDetail, summary="Open a support request",
            responses={200: {"description": "The shared turns and files"}, **_ERRORS})
async def open_support_request(
    request_id: str,
    principal: Principal = Depends(get_current_principal),
) -> SupportRequestDetail:
    """An admin opens a request: the first to open it picks it up (written to Audit), and only the holder reads the
    shared turns, each read an access row, under either setting."""
    tenant_id = _own_admin(principal)
    request = await _run(claim, tenant_id, request_id, admin_id=principal.id)
    cid = request_conversation(request)
    try:
        await asyncio.to_thread(_read, principal, request, cid)
    except Exception as exc:
        logger.error("support_read_unrecorded", tenant_id=tenant_id, request_id=request_id, error=str(exc),
                     error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="The read could not be checked or recorded; nothing was read")
    history = await _history(cid, project_id=request.project_id or "", tenant_id=tenant_id,
                             owner_id=request.granted_by, operation="api.support_read")
    wanted = set(shared_turn_times(request, cid))
    turns = [t for t in turns_of(history) if t.at in wanted]
    files = await asyncio.to_thread(_files, request)
    return SupportRequestDetail(request=_view(request, principal.id), turns=[t.items for t in turns], files=files,
                                missing_turns=len(wanted) - len(turns))


@router.post("/requests/{request_id}/withdraw", response_model=SupportRequestView,
             summary="Withdraw your support request", responses={200: {"description": "Withdrawn"}, **_ERRORS})
async def withdraw_support_request(request_id: str,
                                   principal: Principal = Depends(get_current_principal)) -> SupportRequestView:
    """Take your share back now; nobody reads it after. Written to Audit first."""
    _project, tenant_id, person_id = get_principal_context(principal)
    return _view(await _run(withdraw, tenant_id, request_id, person_id=person_id), person_id)


@router.post("/requests/{request_id}/close", response_model=SupportRequestView, summary="Close a support request",
             responses={200: {"description": "Closed"}, **_ERRORS})
async def close_support_request(
    request_id: str,
    principal: Principal = Depends(get_current_principal),
) -> SupportRequestView:
    """Close a request (done, or not the organization's to handle); any admin of the organization may."""
    tenant_id = _own_admin(principal)
    await _run(get_request, tenant_id, request_id)
    return _view(await _run(close, tenant_id, request_id, admin_id=principal.id), principal.id)


__all__ = ["router"]
