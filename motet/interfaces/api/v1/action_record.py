"""
Motet - Action record API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    The action record: what an organization's agents did (one entry per
    tool call, one per turn), where it is kept, and who reviews it.

    GET    /api/v1/action-record/scopes            where the record is on and
                                                   for how long; the
                                                   organization's setting
    POST   /api/v1/action-record/scopes            turn it on for the
                                                   organization, a project, an
                                                   agent (7 to 365 days)
    DELETE /api/v1/action-record/scopes/{id}       turn it off there
    GET    /api/v1/action-record/reviewers         who reviews, where
    POST   /api/v1/action-record/reviewers         assign a reviewer to a
                                                   project or agent
    DELETE /api/v1/action-record/reviewers/{id}    remove one
    GET    /api/v1/action-record/entries           entries, newest first: an
                                                   admin's are the
                                                   organization's, a
                                                   reviewer's those they
                                                   review, a member's their own
    POST   /api/v1/action-record/entries/{id}/open an entry with its content
                                                   (arguments and result,
                                                   message and reply)

    Opening an entry goes through the access check: the person's own, a
    reviewer's (basis ``review``), or an admin's inside a case or with a
    reason. Every read but the person's own writes an access row
    (``api.action_view``) first. Changes write their Audit rows first.

Dependencies:
    - motet.core.oversight.action_record: the scopes, their record and projection
    - motet.core.activity.store: the entries
    - motet.core.privacy.grants: reviewer grants
    - ..shared.content_access: the check and its access row

Usage:
    curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/action-record/scopes \\
        -d '{"project_id": "default", "retention_days": 90}'

Notes:
    - Reviewers exist only under the organization's ``with_reason``
      setting: under ``off`` none can be assigned, and existing reviewers
      open nothing. Under ``off`` entries keep their clear part only.
    - Entries are metadata until opened; listing them writes no access row.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, TypeVar

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ....core.oversight.action_record import (
    DEFAULT_RETENTION_DAYS, MAX_RETENTION_DAYS, MIN_RETENTION_DAYS, ActionRecordError, RecordScope, add_scope,
    get_action_scope_record, remove_scope,
)
from ....core.types import Principal
from ..shared.auth import get_current_principal, is_tenant_admin, require_tenant_access, require_tenant_admin
from ..shared.records_changed import publishes
from ..shared.content_access import admin_access_off_http, authorize_content_read
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals
from ..shared.scope import ManageAppScope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/action-record", tags=["action-record"])

T = TypeVar("T")
VIEW_ACTION = "api.action_view"
REVIEWER_ASSIGNED = "reviewer.assigned"
REVIEWER_REMOVED = "reviewer.removed"
_ERRORS: Dict[int | str, Dict[str, str]] = {
    403: {"description": "Not an admin of the organization, or its admin data access is off"},
    404: {"description": "No such scope, reviewer or entry"},
    409: {"description": "The record is already on there"},
    422: {"description": "Retention out of range, or no member named"},
    503: {"description": "The Audit record, the catalog or the activity record could not be written or read"},
}


class ScopeView(BaseModel):
    """One place the action record is on."""

    scope_id: str = Field(..., description="The scope's id")
    project_id: Optional[str] = Field(None, description="The project; null for every project")
    agent_id: Optional[str] = Field(None, description="The agent; null for every agent")
    retention_days: int = Field(..., description="How many days entries are kept",
                                json_schema_extra={"example": DEFAULT_RETENTION_DAYS})
    created_by: str = Field("", description="Who turned it on")
    created_at: datetime = Field(..., description="When")


class ScopeList(BaseModel):
    """Where the organization keeps the action record."""

    scopes: List[ScopeView] = Field(default_factory=list, description="Scopes by project and agent")
    admin_data_access: str = Field(..., description="with_reason (entries keep their content) or off (clear part "
                                                    "only, no reviewers)")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names of the people listed")


class ScopeCreate(BaseModel):
    """Where to turn the action record on."""

    project_id: Optional[str] = Field(None, description="A project; omitted for every project")
    agent_id: Optional[str] = Field(None, description="An agent; omitted for every agent")
    retention_days: int = Field(DEFAULT_RETENTION_DAYS, ge=MIN_RETENTION_DAYS, le=MAX_RETENTION_DAYS,
                                description="How many days entries are kept",
                                json_schema_extra={"example": DEFAULT_RETENTION_DAYS})


class ReviewerView(BaseModel):
    """One reviewer assignment."""

    grant_id: str = Field(..., description="The assignment's id")
    principal_id: str = Field(..., description="The reviewer")
    project_id: Optional[str] = Field(None, description="The project; null for every project")
    agent_id: Optional[str] = Field(None, description="The agent; null for every agent")
    assigned_by: str = Field("", description="Who assigned them")
    assigned_at: datetime = Field(..., description="When")


class ReviewerList(BaseModel):
    """The organization's reviewers."""

    reviewers: List[ReviewerView] = Field(default_factory=list, description="Assignments")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names of the people listed")


class ReviewerCreate(BaseModel):
    """A reviewer to assign."""

    principal_id: str = Field(..., description="The member who reviews")
    project_id: Optional[str] = Field(None, description="A project; omitted for every project")
    agent_id: Optional[str] = Field(None, description="An agent; omitted for every agent")


class EntryView(BaseModel):
    """One entry's metadata: what happened, never what was said."""

    entry_id: str = Field(..., description="The entry's id")
    principal_id: str = Field("", description="Whose turn it was")
    project_id: str = Field("", description="The project")
    agent_id: str = Field("", description="The agent")
    conversation_id: str = Field("", description="The conversation")
    task_id: str = Field("", description="The task")
    command_id: str = Field("", description="The command")
    command_type: str = Field("", description="core.tool_execution for a tool call, core.agent_turn for a turn")
    tool_name: str = Field("", description="The tool called (blank for a turn)")
    target: str = Field("", description="The system the tool reached (an MCP server, a bundle, core)")
    approval_id: str = Field("", description="The approval the call ran under")
    status: str = Field("", description="completed, failed or cancelled")
    error_class: str = Field("", description="The error's class when it failed")
    duration_ms: Optional[int] = Field(None, description="How long it took")
    created_at: str = Field(..., description="When it finished")
    expires_at: str = Field(..., description="When the entry is deleted")
    content_kept: bool = Field(False, description="Whether its content was recorded (not under off)")


class EntryList(BaseModel):
    """Entries, newest first."""

    entries: List[EntryView] = Field(default_factory=list, description="The entries")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names of the people listed")


class EntryOpen(BaseModel):
    """Why an admin opens an entry, when no case or review covers it."""

    reason: Optional[str] = Field(None, max_length=500, description="Why (5 to 500 characters), kept on the "
                                                                    "access row; needed only for an admin's read "
                                                                    "without a case")


class EntryDetail(BaseModel):
    """An entry with its content."""

    entry: EntryView = Field(..., description="The entry's metadata")
    data: Any = Field(None, description="A tool call's arguments, or a turn's message")
    outcome: Any = Field(None, description="A tool call's result, or a turn's reply")
    basis: str = Field(..., description="Why the caller may read it: owner, review, case or reason")


async def _run(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except ActionRecordError as refused:
        status = 409 if "already on" in str(refused) else 422
        raise HTTPException(status_code=status, detail=str(refused))
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("action_record_failed", error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The action record could not be read or changed right now")


def _scope_view(scope: RecordScope) -> ScopeView:
    return ScopeView(scope_id=scope.scope_id, project_id=scope.project_id or None, agent_id=scope.agent_id or None,
                     retention_days=scope.retention_days, created_by=scope.created_by, created_at=scope.created_at)


def _setting(tenant_id: str) -> Any:
    from ....core.tenancy.tenant_registry import TenantRegistry

    return TenantRegistry().get_tenant(tenant_id).admin_data_access


@router.get("/scopes", response_model=ScopeList, summary="Where the action record is on",
            responses={200: {"description": "The scopes"}, **_ERRORS})
async def list_scopes(scope: ManageAppScope = Depends(get_manage_app_scope),
                      principal: Principal = Depends(get_current_principal)) -> ScopeList:
    """Where the organization keeps the action record, for how long, and its admin data access setting."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    scopes = await _run(get_action_scope_record().list, tenant_id)
    setting = await _run(_setting, tenant_id)
    names = await resolve_principals([tenant_id], {s.created_by for s in scopes if s.created_by})
    return ScopeList(scopes=[_scope_view(s) for s in scopes], admin_data_access=setting.value, principals=names)


@router.post("/scopes", dependencies=[Depends(publishes("policy"))], response_model=ScopeView, summary="Turn the action record on",
             responses={200: {"description": "The scope, added"}, **_ERRORS})
async def create_scope(body: ScopeCreate, scope: ManageAppScope = Depends(get_manage_app_scope),
                       principal: Principal = Depends(get_current_principal)) -> ScopeView:
    """Keep the action record for a project, an agent or the organization (written to Audit first)."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    added = await _run(add_scope, tenant_id, actor=principal.id, project_id=body.project_id or "",
                       agent_id=body.agent_id or "", retention_days=body.retention_days)
    return _scope_view(added)


@router.delete("/scopes/{scope_id}", dependencies=[Depends(publishes("policy"))], response_model=ScopeView, summary="Turn the action record off",
               responses={200: {"description": "The scope, removed"}, **_ERRORS})
async def delete_scope(scope_id: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                       principal: Principal = Depends(get_current_principal)) -> ScopeView:
    """Stop recording there (written to Audit first); entries already kept stay until their retention."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    removed = await _run(remove_scope, tenant_id, scope_id, actor=principal.id)
    if removed is None:
        raise HTTPException(status_code=404, detail="No such scope")
    return _scope_view(removed)


def _reviewer_view(grant: Any) -> ReviewerView:
    return ReviewerView(grant_id=grant.grant_id, principal_id=grant.holder_id, project_id=grant.project_id,
                        agent_id=grant.agent_id, assigned_by=grant.granted_by, assigned_at=grant.starts_at)


def _audit_reviewer(command_type: str, tenant_id: str, actor: str, grant: Any) -> None:
    from ....core.audit.events import record_api_action

    where = f"project {grant.project_id}" if grant.project_id else "every project"
    agent = f", agent {grant.agent_id}" if grant.agent_id else ""
    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": command_type, "task_id": f"reviewers:{tenant_id}",
        "tenant_id": tenant_id, "principal_id": actor, "project_id": grant.project_id,
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), "subject_id": grant.holder_id,
        "grant_id": grant.grant_id, "detail": f"reviewer in {where}{agent}",
    }, strict=True)


def _active_reviewers(tenant_id: str, holder_id: Optional[str] = None) -> List[Any]:
    from ....core.privacy.grants import GrantKind, get_grant_record, open_grants

    if holder_id is not None:
        return open_grants(tenant_id, holder_id, GrantKind.REVIEWER)
    now = datetime.now(timezone.utc)
    return [g for g in get_grant_record().list_kind(tenant_id, GrantKind.REVIEWER, ended_since=now) if g.active(now)]


@router.get("/reviewers", response_model=ReviewerList, summary="List reviewers",
            responses={200: {"description": "The reviewers"}, **_ERRORS})
async def list_reviewers(scope: ManageAppScope = Depends(get_manage_app_scope),
                         principal: Principal = Depends(get_current_principal)) -> ReviewerList:
    """The organization's reviewers and where they review."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    grants = await _run(_active_reviewers, tenant_id)
    names = await resolve_principals([tenant_id], {g.holder_id for g in grants} | {g.granted_by for g in grants})
    return ReviewerList(reviewers=[_reviewer_view(g) for g in grants], principals=names)


@router.post("/reviewers", dependencies=[Depends(publishes("policy"))], response_model=ReviewerView, summary="Assign a reviewer",
             responses={200: {"description": "The assignment"}, **_ERRORS})
async def assign_reviewer(body: ReviewerCreate, scope: ManageAppScope = Depends(get_manage_app_scope),
                          principal: Principal = Depends(get_current_principal)) -> ReviewerView:
    """Make a member a reviewer of the action record for a project, an agent or the organization (Audit first)."""
    from ....core.privacy.grants import Grant, GrantKind, get_grant_record
    from ....core.tenancy.admin_data_access import AdminDataAccess

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    if not body.principal_id.strip():
        raise HTTPException(status_code=422, detail="Name the member who reviews")
    if await _run(_setting, tenant_id) is AdminDataAccess.OFF:
        raise admin_access_off_http("This organization's admin data access is off: reviewers cannot be assigned")
    grant = Grant(grant_id=str(uuid.uuid4()), tenant_id=tenant_id, kind=GrantKind.REVIEWER,
                  holder_id=body.principal_id.strip(), granted_by=principal.id, starts_at=datetime.now(timezone.utc),
                  name="reviewer", project_id=(body.project_id or "").strip() or None,
                  agent_id=(body.agent_id or "").strip() or None)

    def _assign() -> None:
        _audit_reviewer(REVIEWER_ASSIGNED, tenant_id, principal.id, grant)
        get_grant_record().create(grant)

    await _run(_assign)
    return _reviewer_view(grant)


@router.delete("/reviewers/{grant_id}", dependencies=[Depends(publishes("policy"))], response_model=ReviewerView, summary="Remove a reviewer",
               responses={200: {"description": "The assignment, ended"}, **_ERRORS})
async def remove_reviewer(grant_id: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                          principal: Principal = Depends(get_current_principal)) -> ReviewerView:
    """End a reviewer assignment now (written to Audit first)."""
    from ....core.privacy.grants import GrantKind, get_grant_record

    tenant_id = require_tenant_admin(principal, scope.tenant_id)

    def _remove() -> Any:
        record = get_grant_record()
        grant = record.get(tenant_id, grant_id)
        if grant is None or grant.kind != GrantKind.REVIEWER or not grant.active(datetime.now(timezone.utc)):
            raise HTTPException(status_code=404, detail="No such reviewer")
        _audit_reviewer(REVIEWER_REMOVED, tenant_id, principal.id, grant)
        record.end(tenant_id, grant_id, datetime.now(timezone.utc))
        return grant

    return _reviewer_view(await _run(_remove))


def _entry_view(row: Dict[str, Any]) -> EntryView:
    return EntryView(**{k: row.get(k) or "" for k in (
        "entry_id", "principal_id", "project_id", "agent_id", "conversation_id", "task_id", "command_id",
        "command_type", "tool_name", "target", "approval_id", "status", "error_class", "created_at", "expires_at")},
        duration_ms=row.get("duration_ms"), content_kept=bool(row.get("sealed")))


def _reviewed(row: Dict[str, Any], grants: List[Any]) -> bool:
    """Whether one of the reviewer's grants takes in the entry's project and agent."""
    return any((g.project_id is None or g.project_id == row.get("project_id"))
               and (g.agent_id is None or g.agent_id == row.get("agent_id")) for g in grants)


def _list_entries(tenant_id: str, principal_id: str, admin: bool, *, mine: bool, project_id: Optional[str],
                  agent_id: Optional[str], person: Optional[str], conversation_id: Optional[str],
                  before: Optional[str], since: Optional[str], limit: int) -> List[Dict[str, Any]]:
    from ....core.activity.store import action_entries

    filters: Dict[str, Any] = {"agent_id": agent_id, "conversation_id": conversation_id, "before": before,
                               "since": since, "limit": limit, "project_ids": [project_id] if project_id else None}
    if mine:
        return action_entries(tenant_id, principal_id=principal_id, **filters)
    if admin:
        return action_entries(tenant_id, principal_id=person, **filters)
    grants = _active_reviewers(tenant_id, principal_id)
    if not grants:
        return action_entries(tenant_id, principal_id=principal_id, **filters)
    if filters["project_ids"] is None and all(g.project_id for g in grants):
        filters["project_ids"] = sorted({g.project_id for g in grants})
    rows = action_entries(tenant_id, principal_id=person, **filters)
    return [r for r in rows if r.get("principal_id") == principal_id or _reviewed(r, grants)]


@router.get("/entries", response_model=EntryList, summary="List action record entries",
            responses={200: {"description": "The entries, newest first"}, **_ERRORS})
async def list_entries(
    mine: bool = Query(False, description="Only your own turns' entries"),
    agent_id: Optional[str] = Query(None, description="Only this agent's"),
    principal_id: Optional[str] = Query(None, description="Only this person's (admins and reviewers)"),
    conversation_id: Optional[str] = Query(None, description="Only this conversation's"),
    before: Optional[str] = Query(None, description="Entries before this created_at (the next page)"),
    since: Optional[str] = Query(None, description="Entries at or after this time (ISO 8601)"),
    limit: int = Query(50, ge=1, le=200, description="At most this many"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> EntryList:
    """Entries' metadata: an admin's are the organization's, a reviewer's those they review, a member's their own."""
    tenant_id = require_tenant_access(principal, scope.tenant_id)
    admin = is_tenant_admin(principal, tenant_id)
    rows = await _run(_list_entries, tenant_id, principal.id, admin, mine=mine, project_id=scope.project_id,
                      agent_id=agent_id, person=principal_id, conversation_id=conversation_id, before=before,
                      since=since, limit=limit)
    names = await resolve_principals([tenant_id], {r["principal_id"] for r in rows if r.get("principal_id")})
    return EntryList(entries=[_entry_view(r) for r in rows], principals=names)


@router.post("/entries/{entry_id}/open", response_model=EntryDetail, summary="Open an action record entry",
             responses={200: {"description": "The entry with its content"}, **_ERRORS})
async def open_action_entry(entry_id: str, body: EntryOpen, scope: ManageAppScope = Depends(get_manage_app_scope),
                            principal: Principal = Depends(get_current_principal)) -> EntryDetail:
    """An entry's content for its person, a reviewer of it, or an admin inside a case or with a reason (recorded)."""
    from ....core.activity.store import get_entry, open_entry
    from ....core.privacy.access import Item, ItemKind

    tenant_id = require_tenant_access(principal, scope.tenant_id)
    row = await _run(get_entry, tenant_id, entry_id)
    if row is None or row.get("level") != "actions":
        raise HTTPException(status_code=404, detail="No such entry")
    view = _entry_view(row)
    item = Item(ItemKind.ACTION, entry_id, row.get("principal_id") or "", tenant_id, row.get("project_id") or "default",
                agent_id=row.get("agent_id") or None)
    access = await authorize_content_read(principal, item, action=VIEW_ACTION, reason=body.reason)
    content = await _run(open_entry, row) if row.get("sealed") else {}
    return EntryDetail(entry=view, data=content.get("data"), outcome=content.get("outcome"),
                       basis=access.basis.value)


__all__ = ["router"]
