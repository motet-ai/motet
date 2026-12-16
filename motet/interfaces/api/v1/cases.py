"""
Motet - Cases API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-25

Description:
    An organization's cases, for its admins: the reason an admin gives once
    for a piece of work, so they can open the covered people's private
    files and memories while it is open without being asked again.

    GET  /api/v1/cases               open cases and those ended in the last
                                     30 days, newest first; ?subject_id= keeps
                                     the open cases that cover one person
    POST /api/v1/cases               open a case (name, reason, people or a
                                     project, days)
    GET  /api/v1/cases/{id}          one case
    POST /api/v1/cases/{id}/renew    move an open case's end (its holder)
    POST /api/v1/cases/{id}/close    end an open case now (both its parts)
    POST /api/v1/cases/{id}/diagnostics       add a diagnostics part, or renew
                                     it (its holder; hours, 1 to 168)
    POST /api/v1/cases/{id}/diagnostics/end   end the diagnostics part now
    POST /api/v1/cases/{id}/search   search the covered people's files or
                                     conversations (names, pages, dates;
                                     never snippets, passages or titles)

    A case has an access part (read the covered people's content), a
    diagnostics part (record every command in its scope in the activity
    record, data and result sealed; allowed under ``off``, it reads
    nothing) or both. Opening, renewing and closing each write an Audit row
    first (``case.opened``, ``case.renewed``, ``case.closed``,
    ``case.diagnostics_opened``, ``_renewed``, ``_ended``); the reads a case
    allows are access rows carrying its id (Audit's "Access to people's
    data", filtered by case).

Dependencies:
    - motet.core.privacy.cases: open, renew, close, list
    - motet.core.tenancy.tenant_registry: the organization's setting
    - ..shared.auth / ..shared.scope: tenant admins and the Manage scope
    - ..shared.principals: names and emails of holders and covered people

Usage:
    curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \\
        "http://localhost:8000/api/v1/cases?tenant_id=acme" \\
        -d '{"name": "Departure: Ada", "reason": "HR ticket 88, files to hand over", "people": ["ada"]}'

Notes:
    - The organization's tenant admins and platform admins only; a
      platform admin's case is listed on the organization's own page.
    - Under ``admin_data_access: off`` opening and renewing an access part
      answer 403 naming the setting; open cases give no access. A
      diagnostics part opens either way.
    - A row that cannot be written answers 503 and nothing changes.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional, TypeVar

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ....core.privacy.cases import (
    CASE_DEFAULT_DAYS, CASE_MAX_DAYS, DIAGNOSTICS_DEFAULT_HOURS, DIAGNOSTICS_MAX_HOURS, CaseError, CaseErrorCode,
    CaseParts, case_parts, close_case, end_diagnostics, get_case, list_case_parts, list_cases, open_case, renew_case,
    renew_diagnostics,
)
from ....core.privacy.grants import Grant
from ....core.tenancy.admin_data_access import AdminDataAccess
from ....core.types import Principal
from ..shared.auth import get_current_principal, require_tenant_admin
from ..shared.content_access import admin_access_off_http
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals
from ..shared.scope import ManageAppScope, get_manage_app_scope, project_in_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/cases", tags=["cases"])

T = TypeVar("T")

_ERROR_RESPONSES: Dict[int | str, Dict[str, str]] = {
    403: {"description": "Not an admin of the organization, not the case's holder, or admin data access is off"},
    404: {"description": "Case not found"},
    409: {"description": "The case is not open"},
    422: {"description": "Invalid name, reason, scope or days"},
    503: {"description": "The Audit record or the catalog could not be written or read; nothing changed"},
}
_STATUS = {
    CaseErrorCode.INVALID: 422, CaseErrorCode.NOT_FOUND: 404, CaseErrorCode.NOT_OPEN: 409,
    CaseErrorCode.NOT_HOLDER: 403, CaseErrorCode.ADMIN_ACCESS_OFF: 403,
}


class DiagnosticsPart(BaseModel):
    """A case's diagnostics part: where it records more, and until when."""

    grant_id: str = Field(..., description="The part's id (its Audit rows carry it)")
    project_id: Optional[str] = Field(None, description="The project it records; null for the whole organization")
    starts_at: datetime = Field(..., description="When it was opened")
    ends_at: Optional[datetime] = Field(None, description="When it ends unless renewed")
    ended_at: Optional[datetime] = Field(None, description="When it was ended early")
    open: bool = Field(..., description="Whether it records now")


class CaseView(BaseModel):
    """One case: who opened it, why, who it covers and until when, and its diagnostics part."""

    case_id: str = Field(..., description="The case's id (its access rows carry it as grant_id)",
                         json_schema_extra={"example": "5f0c2d3e-…"})
    name: str = Field(..., description="What the work is", json_schema_extra={"example": "Departure: Ada"})
    reason: str = Field(..., description="Why the admin reads the covered people's data",
                        json_schema_extra={"example": "HR ticket 88, files to hand over"})
    holder_id: str = Field(..., description="The admin who opened it and reads under it")
    people: List[str] = Field(default_factory=list, description="The people it covers (empty for a project case)")
    project_id: Optional[str] = Field(None, description="The project it covers, for a project case")
    starts_at: datetime = Field(..., description="When it was opened")
    ends_at: Optional[datetime] = Field(None, description="When it ends unless renewed")
    ended_at: Optional[datetime] = Field(None, description="When it was closed early")
    open: bool = Field(..., description="Whether it gives access now (false for a diagnostics-only case)")
    yours: bool = Field(..., description="Whether the caller holds it (only the holder reads and renews)")
    access: bool = Field(True, description="Whether the case has an access part")
    diagnostics: Optional[DiagnosticsPart] = Field(None, description="Its diagnostics part, if any")


class CaseList(BaseModel):
    """An organization's cases, newest first."""

    cases: List[CaseView] = Field(default_factory=list, description="Open cases, then recently ended ones")
    tenant_id: str = Field(..., description="The organization", json_schema_extra={"example": "acme"})
    admin_data_access: str = Field(..., description="The organization's setting: with_reason or off",
                                   json_schema_extra={"example": "with_reason"})
    principals: Dict[str, PrincipalLabel] = Field(
        default_factory=dict, description="Name and email of each holder and covered person the directory knows")


class CaseOpenRequest(BaseModel):
    """Open a case."""

    name: str = Field(..., min_length=1, max_length=120, description="What the work is",
                      json_schema_extra={"example": "Departure: Ada"})
    reason: str = Field(..., min_length=5, max_length=500, description="Why the covered people's data is read",
                        json_schema_extra={"example": "HR ticket 88, files to hand over"})
    people: List[str] = Field(default_factory=list, description="The people it covers; or name a project",
                              json_schema_extra={"example": ["ada"]})
    project_id: Optional[str] = Field(None, description="Cover everyone in this project instead of named people")
    days: int = Field(CASE_DEFAULT_DAYS, ge=1, le=CASE_MAX_DAYS, description="How long its access part lasts",
                      json_schema_extra={"example": 7})
    access: bool = Field(True, description="Open an access part (refused when admin data access is off)")
    diagnostics_hours: Optional[int] = Field(
        None, ge=1, le=DIAGNOSTICS_MAX_HOURS,
        description="Also record every command in the case's scope (its project, or the organization for named "
                    "people) for this many hours, data and result sealed; allowed under off",
        json_schema_extra={"example": DIAGNOSTICS_DEFAULT_HOURS})


class DiagnosticsRequest(BaseModel):
    """Add a diagnostics part to an open case, or renew it."""

    hours: int = Field(DIAGNOSTICS_DEFAULT_HOURS, ge=1, le=DIAGNOSTICS_MAX_HOURS,
                       description="Hours from now until it ends", json_schema_extra={"example": 24})


class CaseRenewRequest(BaseModel):
    """Renew an open case."""

    days: int = Field(CASE_DEFAULT_DAYS, ge=1, le=CASE_MAX_DAYS, description="Days from now until it ends",
                      json_schema_extra={"example": 7})


def _view(case: Any, caller_id: str) -> CaseView:
    """A case (its parts, or one grant) as the API shows it."""
    parts = case if isinstance(case, CaseParts) else None
    main: Grant = parts.main if parts is not None else case
    now = datetime.now(timezone.utc)
    access = parts.access if parts is not None else (main if main.kind.value == "case_access" else None)
    diag = parts.diagnostics if parts is not None else (main if main.kind.value == "case_diagnostics" else None)
    return CaseView(case_id=main.case_id or main.grant_id, name=main.name, reason=main.reason,
                    holder_id=main.holder_id, people=list(main.people), project_id=main.project_id,
                    starts_at=main.starts_at, ends_at=main.ends_at, ended_at=main.ended_at,
                    open=bool(access and access.active(now)), yours=main.holder_id == caller_id,
                    access=access is not None,
                    diagnostics=DiagnosticsPart(grant_id=diag.grant_id, project_id=diag.project_id,
                                                starts_at=diag.starts_at, ends_at=diag.ends_at,
                                                ended_at=diag.ended_at, open=diag.active(now)) if diag else None)


def _setting(tenant_id: str) -> AdminDataAccess:
    from ....core.tenancy.tenant_registry import TenantRegistry

    return TenantRegistry().get_tenant(tenant_id).admin_data_access


async def _run(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a case change off the loop; CaseError → its status, anything else → 503."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except CaseError as refused:
        if refused.code is CaseErrorCode.ADMIN_ACCESS_OFF:
            raise admin_access_off_http(refused.message)
        raise HTTPException(status_code=_STATUS[refused.code], detail=refused.message)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("case_change_failed", error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The case could not be changed right now; nothing changed")


@router.get("", response_model=CaseList, summary="List the organization's cases",
            responses={200: {"description": "The cases"}, **_ERROR_RESPONSES})
async def get_cases(
    subject_id: Optional[str] = Query(None, description="Only the open cases that cover this person"),
    include_ended: bool = Query(True, description="Include cases ended in the last 30 days"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> CaseList:
    """The organization's cases: open ones, then recently ended; or the open cases covering one person."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    project_id = scope.project_id
    cases: List[Any]
    if subject_id:
        cases = await _run(list_cases, tenant_id, include_ended=include_ended, subject_id=subject_id,
                           project_id=project_id)
    else:
        cases = await _run(list_case_parts, tenant_id, include_ended=include_ended)
    setting = await _run(_setting, tenant_id)
    mains = [c.main if isinstance(c, CaseParts) else c for c in cases]
    ids = {c.holder_id for c in mains} | {p for c in mains for p in c.people}
    names = await resolve_principals([tenant_id], ids)
    return CaseList(cases=[_view(c, principal.id) for c in cases], tenant_id=tenant_id,
                    admin_data_access=setting.value, principals=names)


@router.post("", response_model=CaseView, summary="Open a case",
             responses={200: {"description": "The case, open"}, **_ERROR_RESPONSES})
async def post_case(
    body: CaseOpenRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> CaseView:
    """Open a case covering named people or a project, with an access part, a diagnostics part or both; its Audit
    rows (case.opened, case.diagnostics_opened) are written first."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    project_id = project_in_scope(principal, tenant_id, body.project_id)[1] if body.project_id else None
    setting = await _run(_setting, tenant_id)
    case = await _run(open_case, tenant_id=tenant_id, holder_id=principal.id, name=body.name, reason=body.reason,
                      setting=setting, people=body.people, project_id=project_id, days=body.days,
                      access=body.access, diagnostics_hours=body.diagnostics_hours)
    return _view(await _run(case_parts, tenant_id, case.case_id or case.grant_id), principal.id)


@router.get("/{case_id}", response_model=CaseView, summary="Get one case",
            responses={200: {"description": "The case"}, **_ERROR_RESPONSES})
async def get_one_case(
    case_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> CaseView:
    """One case of the organization, with its parts."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return _view(await _run(case_parts, tenant_id, case_id), principal.id)


@router.post("/{case_id}/renew", response_model=CaseView, summary="Renew an open case",
             responses={200: {"description": "The case with its new end"}, **_ERROR_RESPONSES})
async def renew_one_case(
    case_id: str,
    body: CaseRenewRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> CaseView:
    """Move an open case's end to ``days`` from now; only its holder may. Its Audit row is written first."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    setting = await _run(_setting, tenant_id)
    case = await _run(renew_case, tenant_id, case_id, actor_id=principal.id, setting=setting, days=body.days)
    return _view(case, principal.id)


@router.post("/{case_id}/close", response_model=CaseView, summary="Close an open case",
             responses={200: {"description": "The case, ended"}, **_ERROR_RESPONSES})
async def close_one_case(
    case_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> CaseView:
    """End an open case now, both its parts; its holder or any admin of the organization may. Its Audit rows are
    written first."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    await _run(close_case, tenant_id, case_id, actor_id=principal.id)
    return _view(await _run(case_parts, tenant_id, case_id), principal.id)


@router.post("/{case_id}/diagnostics", response_model=CaseView, summary="Add or renew a case's diagnostics part",
             responses={200: {"description": "The case with its diagnostics part"}, **_ERROR_RESPONSES})
async def renew_case_diagnostics(
    case_id: str,
    body: DiagnosticsRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> CaseView:
    """Record every command in the case's scope for ``hours`` from now (a new part on an open case, or the open
    part renewed); only its holder may, under either setting. Its Audit row is written first."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return _view(await _run(renew_diagnostics, tenant_id, case_id, actor_id=principal.id, hours=body.hours),
                 principal.id)


@router.post("/{case_id}/diagnostics/end", response_model=CaseView, summary="End a case's diagnostics part",
             responses={200: {"description": "The case with its diagnostics part ended"}, **_ERROR_RESPONSES})
async def end_case_diagnostics(
    case_id: str,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> CaseView:
    """Stop recording more for the case's scope now; any admin of the organization may. Its Audit row is
    written first; what was recorded is kept seven days, then deleted."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    return _view(await _run(end_diagnostics, tenant_id, case_id, actor_id=principal.id), principal.id)


#: The most people one case search covers (a project case covers everyone with data in the project).
CASE_SEARCH_PEOPLE_LIMIT = 50
FILE_SEARCH_ACTION = "api.file_search"
CONVERSATION_SEARCH_ACTION = "api.conversation_search_admin"


class CaseSearchRequest(BaseModel):
    """Search the content of the covered people's files or conversations inside a case."""

    query: str = Field(..., min_length=1, max_length=1000, description="What to find, in natural language; kept "
                       "on each access row", json_schema_extra={"example": "the Northwind contract renewal"})
    kind: Literal["files", "conversations"] = Field(..., description="Search files or conversations",
                                                   json_schema_extra={"example": "files"})


class CaseFileHit(BaseModel):
    """A covered person's file that matches: its name and the pages that matched, never a snippet."""

    artifact_id: str = Field(..., description="The file's artifact id")
    file: str = Field(..., description="Its name", json_schema_extra={"example": "contract.pdf"})
    owner_id: str = Field(..., description="Whose file it is")
    pages: List[int] = Field(default_factory=list, description="The pages that matched, when the file has pages")
    score: float = Field(..., description="The best match's score, 0 to 1")


class CaseConversationHit(BaseModel):
    """A covered person's conversation that matches: which and when, never what was said or its title."""

    conversation_id: str = Field(..., description="The conversation")
    owner_id: str = Field(..., description="Whose conversation it is")
    dates: List[str] = Field(default_factory=list, description="The days the matching passages were said")
    score: float = Field(..., description="The best match's score, 0 to 1")


class CaseSearchResponse(BaseModel):
    """What a search inside a case found, per covered person, without content."""

    case_id: str = Field(..., description="The case")
    project_id: str = Field(..., description="The project searched (the case's, or the Manage scope's)")
    kind: str = Field(..., description="files or conversations")
    query: str = Field(..., description="What was searched for")
    people_searched: List[str] = Field(default_factory=list, description="Whose data was searched")
    files: List[CaseFileHit] = Field(default_factory=list, description="Matching files (kind files)")
    conversations: List[CaseConversationHit] = Field(default_factory=list,
                                                    description="Matching conversations (kind conversations)")
    truncated: bool = Field(False, description="Whether more people were covered than one search reaches")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names of the people found")


def _project_owners(tenant_id: str, project_id: str, kind: str) -> List[str]:
    """Everyone with files (or conversations) in the project, for a project case."""
    if kind == "conversations":
        from ....core.conversations.registry import list_project_conversations_sync

        rows, _more = list_project_conversations_sync(project_id, tenant_id, limit=None)
        return sorted({r["owner_id"] for r in rows})
    from ....core.artifacts import ArtifactKind, get_artifact_store

    metas = get_artifact_store().list(kind=ArtifactKind.USER_UPLOAD, limit=5000, tenant_id=tenant_id,
                                      principal_id=None, project_id=project_id)
    return sorted({str(m.principal_id) for m in metas if m.principal_id})


async def _search_person_files(query: str, *, tenant_id: str, project_id: str, person: str) -> List[CaseFileHit]:
    """The person's files that match ``query`` (their own only), grouped by file, without snippets."""
    from ....core.artifacts import get_artifact_store
    from ....core.artifacts.project_files import project_metadata
    from ....core.commands.builtin.rag import rag_retrieve_context
    from ....core.commands.command_data_classes import RagRetrieveContextData
    from ..shared.run_as import run_command_data

    data = await run_command_data(rag_retrieve_context, RagRetrieveContextData(
        query_text=query, scope="principal", top_k=20, token_budget=8000),
        project_id=project_id, tenant_id=tenant_id, principal_id=person)
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for chunk in data.get("chunks") or []:
        if isinstance(chunk, dict) and chunk.get("source_artifact_id"):
            grouped.setdefault(str(chunk["source_artifact_id"]), []).append(chunk)
    store = get_artifact_store()
    hits: List[CaseFileHit] = []
    for source_id, chunks in grouped.items():
        meta = await asyncio.to_thread(project_metadata, store, source_id, tenant_id=tenant_id, project_id=project_id)
        if meta is None or str(meta.principal_id or "") != person:
            continue  # a file shared with the project by someone else: not this person's
        pages = sorted({int(c["page_number"]) for c in chunks if str(c.get("page_number") or "").isdigit()})
        score = max(float(c.get("hybrid_score") or c.get("similarity") or 0.0) for c in chunks)
        hits.append(CaseFileHit(artifact_id=source_id, file=str((meta.metadata or {}).get("filename") or source_id),
                                owner_id=person, pages=pages, score=score))
    return hits


async def _search_person_conversations(query: str, *, tenant_id: str, project_id: str,
                                       person: str) -> List[CaseConversationHit]:
    """The person's conversations that match ``query``, grouped by conversation, without passages or titles."""
    from ....core.commands.builtin.memory import conversation_search
    from ....core.commands.command_data_classes import ConversationSearchData
    from ..shared.run_as import run_command_data

    data = await run_command_data(conversation_search, ConversationSearchData(
        query=query, limit=20, include_current=True), project_id=project_id, tenant_id=tenant_id, principal_id=person)
    grouped: Dict[str, CaseConversationHit] = {}
    for r in data.get("results") or []:
        cid = str(r.get("conversation_id") or "")
        if not cid:
            continue
        hit = grouped.setdefault(cid, CaseConversationHit(conversation_id=cid, owner_id=person, score=0.0))
        if r.get("date") and r["date"] not in hit.dates:
            hit.dates.append(str(r["date"]))
        hit.score = max(hit.score, float(r.get("score") or 0.0))
    return list(grouped.values())


@router.post("/{case_id}/search", response_model=CaseSearchResponse,
             summary="Search the covered people's files or conversations inside a case",
             responses={200: {"description": "What matched, per person, without content"}, **_ERROR_RESPONSES})
async def search_in_case(
    case_id: str,
    body: CaseSearchRequest,
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> CaseSearchResponse:
    """Search the content of the people an open case of yours covers: their files (name and matching pages) or
    their conversations (which, and the days), never a snippet, passage or title. Before each person's data is
    searched an access row is written with the query (``api.file_search`` / ``api.conversation_search_admin``).
    Only the case's holder, while it is open and the organization's setting is with_reason."""
    from ....core.privacy.access import Access, AccessBasis, Item, ItemKind, Reader, record_access
    from ....core.tenancy.admin_data_access import AdminDataAccess

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    case = await _run(get_case, tenant_id, case_id)
    if case.holder_id != principal.id:
        raise HTTPException(status_code=403, detail="Only the admin who opened a case searches under it")
    if not case.active(datetime.now(timezone.utc)):
        raise HTTPException(status_code=409, detail="The case is not open")
    if await _run(_setting, tenant_id) is AdminDataAccess.OFF:
        raise admin_access_off_http("This organization's admin data access is off: nobody searches people's data")
    project_id = case.project_id or project_in_scope(principal, tenant_id, scope.project_id)[1]
    people = list(case.people) or await _run(_project_owners, tenant_id, project_id, body.kind)
    truncated = len(people) > CASE_SEARCH_PEOPLE_LIMIT
    people = people[:CASE_SEARCH_PEOPLE_LIMIT]
    query = " ".join(body.query.split())
    kind = ItemKind.FILE if body.kind == "files" else ItemKind.CONVERSATION
    action = FILE_SEARCH_ACTION if body.kind == "files" else CONVERSATION_SEARCH_ACTION
    reader = Reader(principal_id=principal.id, project_id=project_id, admin=True)
    access = Access(AccessBasis.CASE, grant_id=case.grant_id, reason=f"search: {query}")
    out = CaseSearchResponse(case_id=case.grant_id, project_id=project_id, kind=body.kind, query=query,
                             truncated=truncated)
    for person in people:
        item = Item(kind, "search", owner_id=person, tenant_id=tenant_id, project_id=project_id)
        await _run(record_access, access, reader, item, action=action)
        out.people_searched.append(person)
        try:
            if body.kind == "files":
                out.files += await _search_person_files(query, tenant_id=tenant_id, project_id=project_id,
                                                         person=person)
            else:
                out.conversations += await _search_person_conversations(query, tenant_id=tenant_id,
                                                                         project_id=project_id, person=person)
        except Exception as exc:
            logger.error("case_search_failed", case_id=case.grant_id, kind=body.kind, error=str(exc),
                         error_type=type(exc).__name__)
            raise HTTPException(status_code=503, detail="The search could not run right now")
    out.files.sort(key=lambda h: -h.score)
    out.conversations.sort(key=lambda h: -h.score)
    out.principals = await resolve_principals([tenant_id], set(people))
    return out


__all__ = ["router"]
