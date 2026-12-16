"""
Motet - Previews API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    The person's previews. A preview shows a server a managed process runs
    in a conversation's workspace, on its own address, to the person who
    owns the conversation; the agent opens one with ``core.code_preview``.

    Endpoints:
    - GET /api/v1/previews?conversation_id=...
        The previews of one of the caller's conversations, open and
        recently ended, newest first.
    - POST /api/v1/previews/{preview_id}/open
        A one-time link that opens one of the caller's open previews in
        their browser: the relay swaps it for a cookie on the preview's
        own name, so the Motet sign-in never reaches the preview.
    - POST /api/v1/previews/{preview_id}/wake
        Wake the workspace of one of the caller's sleeping previews (the
        relay's "asleep" page) and wait until the relay reaches it again.
    - POST /api/v1/previews/{preview_id}/close
        End one of the caller's previews; its address then says it was
        closed.

    Authentication:
    JWT or service account, in the caller's project. Only the person who
    owns the conversation sees or acts on its previews; admins get none.

Dependencies:
    - ....core.previews.store: the records and the relay's announcement
    - ..shared.ownership: the conversation is the caller's
    - ..shared.auth: the principal

Usage:
    curl -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/v1/previews?conversation_id=c1"
    curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{"path": "/"}' \
        "http://localhost:8000/api/v1/previews/k3j2.../open"
    curl -X POST -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/v1/previews/k3j2.../close"

Notes:
    - Another person's preview, or one of another project, answers 404, as
      a missing one does.
    - ``url`` is empty on a stack with no preview relay, and ``open``
      answers 503 there.
    - An open link is valid for two minutes and once.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Union
from urllib.parse import urlencode

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..shared.auth import get_current_principal
from ..shared.ownership import own_conversation
from ....core.previews.store import TICKET_TTL_S, PreviewRecord, PreviewStore, preview_url
from ....core.types import Principal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/previews", tags=["previews"])


class PreviewView(BaseModel):
    """One preview as its owner sees it."""

    id: str = Field(..., description="The preview's id; its address is p-<id> under the preview domain",
                    json_schema_extra={"example": "k3j2m4n5p6q7r8s2"})
    conversation_id: str = Field(..., description="The conversation whose workspace runs the server",
                                 json_schema_extra={"example": "conv-1"})
    process: str = Field(..., description="The managed process serving it", json_schema_extra={"example": "web"})
    port: int = Field(..., description="The port it shows", json_schema_extra={"example": 5173})
    state: str = Field(..., description="open or ended", json_schema_extra={"example": "open"})
    url: str = Field("", description="Its address; empty on a stack with no preview relay",
                     json_schema_extra={"example": "https://p-k3j2m4n5p6q7r8s2.preview.example/"})
    live: bool = Field(False, description="The workspace is connected to the relay; false while it sleeps",
                       json_schema_extra={"example": True})
    ended_reason: str = Field("", description="Why it ended: closed, process_stopped, reset, conversation_deleted, "
                                              "expired", json_schema_extra={"example": ""})
    ended_because: str = Field("", description="The reason in words", json_schema_extra={"example": ""})
    created_at: float = Field(..., description="Unix epoch seconds it was opened",
                              json_schema_extra={"example": 1793570123.0})
    last_request_at: float = Field(0.0, description="Unix epoch seconds of its last request through the relay",
                                   json_schema_extra={"example": 0.0})


class PreviewList(BaseModel):
    """The previews of one conversation."""

    conversation_id: str = Field(..., description="The conversation", json_schema_extra={"example": "conv-1"})
    previews: List[PreviewView] = Field(default_factory=list, description="Newest first")


class PreviewOpenRequest(BaseModel):
    """Where in the preview to land."""

    path: str = Field("/", description="The page to open, from the preview's root",
                      json_schema_extra={"example": "/"})


class PreviewLink(BaseModel):
    """A one-time link that opens a preview in the caller's browser."""

    url: str = Field(..., description="Open it in the browser; it is spent at the first request",
                     json_schema_extra={"example": "https://p-k3j2m4n5p6q7r8s2.preview.example/__motet/enter?t=..."})
    expires_in: int = Field(..., description="Seconds the link stays valid", json_schema_extra={"example": 120})


_ERRORS: Dict[Union[int, str], Dict[str, Any]] = {
    401: {"description": "Not authenticated"},
    404: {"description": "Not the caller's conversation or preview"},
}


def _view(record: PreviewRecord, base_url: str) -> PreviewView:
    return PreviewView(**{k: v for k, v in record.public(base_url).items() if k in PreviewView.model_fields})


def _base_url(store: PreviewStore) -> str:
    relay = store.relay()
    return relay.base_url if relay else ""


async def _own_preview(principal: Principal, preview_id: str) -> PreviewRecord:
    """The caller's preview: its conversation theirs, in their project; 404 otherwise."""
    from ..shared import get_principal_context

    project_id, tenant_id, principal_id = get_principal_context(principal)
    record = await asyncio.to_thread(PreviewStore().get, tenant_id, preview_id)
    if record is None or record.owner_id != principal_id or record.project_id != project_id:
        raise HTTPException(status_code=404, detail=f"No preview {preview_id} of yours")
    await own_conversation(principal, record.conversation_id)
    return record


@router.get(
    "",
    response_model=PreviewList,
    summary="List a conversation's previews",
    description=(
        "The previews of one of the caller's conversations, open and recently ended, newest first. A preview shows a "
        "server running in the conversation's workspace to the person who owns the conversation."
    ),
    responses={200: {"description": "The conversation's previews"}, **_ERRORS},
)
async def list_previews(
    conversation_id: str = Query(..., description="The conversation", json_schema_extra={"example": "conv-1"}),
    principal: Principal = Depends(get_current_principal),
) -> PreviewList:
    """List the previews of one of the authenticated person's conversations."""
    _project, tenant_id, _principal_id = await own_conversation(principal, conversation_id)
    store = PreviewStore()
    records = await asyncio.to_thread(store.for_conversation, tenant_id, conversation_id)
    base_url = await asyncio.to_thread(_base_url, store)
    return PreviewList(conversation_id=conversation_id, previews=[_view(r, base_url) for r in records])


@router.post(
    "/{preview_id}/close",
    response_model=PreviewView,
    summary="Close a preview",
    description="End one of the caller's previews; its address then says it was closed. An ended one stays as it is.",
    responses={200: {"description": "The preview, ended"}, **_ERRORS},
)
async def close_preview(preview_id: str, principal: Principal = Depends(get_current_principal)) -> PreviewView:
    """Close one of the authenticated person's previews."""
    record = await _own_preview(principal, preview_id)
    store = PreviewStore()
    ended = await asyncio.to_thread(store.end, record.tenant_id, record.id, "closed")
    return _view(ended or record, await asyncio.to_thread(_base_url, store))


@router.post(
    "/{preview_id}/open",
    response_model=PreviewLink,
    summary="Open a preview",
    description=(
        "A one-time link that opens one of the caller's open previews in their browser, valid for two minutes. The "
        "preview relay swaps it for a cookie on the preview's own address, valid an hour from the last request."
    ),
    responses={200: {"description": "The link"}, **_ERRORS, 409: {"description": "The preview ended"},
               503: {"description": "This stack has no preview relay"}},
)
async def open_preview(
    preview_id: str, body: Optional[PreviewOpenRequest] = Body(default=None),
    principal: Principal = Depends(get_current_principal),
) -> PreviewLink:
    """Mint a one-time link to one of the authenticated person's previews."""
    record = await _own_preview(principal, preview_id)
    if not record.is_open:
        raise HTTPException(status_code=409, detail=f"This preview ended: {record.public()['ended_because']}")
    store = PreviewStore()
    relay = await asyncio.to_thread(store.relay)
    if relay is None:
        raise HTTPException(status_code=503, detail="This Motet stack has no preview relay")
    ticket = await asyncio.to_thread(store.mint_ticket, record.tenant_id, record.id, record.owner_id)
    asked = body.path if body is not None else "/"
    path = asked if asked.startswith("/") and not asked.startswith("//") else "/"
    query = urlencode({"t": ticket, "next": path})
    return PreviewLink(url=preview_url(relay.base_url, record.id, f"/__motet/enter?{query}"), expires_in=TICKET_TTL_S)


class PreviewWoken(BaseModel):
    """What a wake left the preview as."""

    preview_id: str = Field(..., description="The preview", json_schema_extra={"example": "k3j2m4n5p6q7r8s2"})
    live: bool = Field(..., description="The relay reaches the workspace again", json_schema_extra={"example": True})
    state: str = Field(..., description="open, or ended when its process did not come back",
                       json_schema_extra={"example": "open"})
    ended_because: str = Field("", description="Why it ended, in words", json_schema_extra={"example": ""})


@router.post(
    "/{preview_id}/wake",
    response_model=PreviewWoken,
    summary="Wake a preview",
    description=(
        "Wake the conversation workspace of one of the caller's open previews, after the workspace was put to sleep, "
        "and wait until the preview relay reaches it again. Its server comes back as it was, or the preview ends "
        "when the server was not kept."
    ),
    responses={200: {"description": "The preview after the wake"}, **_ERRORS, 409: {"description": "The preview ended"},
               502: {"description": "The workspace could not be woken"}},
)
async def wake_preview(preview_id: str, principal: Principal = Depends(get_current_principal)) -> PreviewWoken:
    """Wake the workspace behind one of the authenticated person's previews, as that person."""
    from ..shared.run_as import CommandRunFailed, run_command_data
    from ....core.commands.builtin.previews import PreviewWakeData, preview_wake

    record = await _own_preview(principal, preview_id)
    if not record.is_open:
        raise HTTPException(status_code=409, detail=f"This preview ended: {record.public()['ended_because']}")
    try:
        data = await run_command_data(preview_wake, PreviewWakeData(preview_id=record.id), project_id=record.project_id,
                                      tenant_id=record.tenant_id, principal_id=record.owner_id)
    except CommandRunFailed as exc:
        logger.error("preview_wake_failed", preview_id=preview_id, error=str(exc))
        raise HTTPException(status_code=502, detail=f"The workspace could not be woken: {exc}")
    return PreviewWoken.model_validate({k: v for k, v in data.items() if k in PreviewWoken.model_fields})
