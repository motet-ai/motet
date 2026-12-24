"""
Motet - Approvals API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Calls that wait for approval under the organization's tool policy, and
    who approves them.

    GET    /api/v1/approvals?mine=true           the caller's own requests
                                                 (``conversation_id`` narrows)
    GET    /api/v1/approvals                     the requests the caller
                                                 decides (an admin: every one
                                                 of the organization's)
    GET    /api/v1/approvals/{id}                one request; its person and
                                                 its approvers read the calls
                                                 and their arguments (an
                                                 approver's read is an access
                                                 row, basis ``approval``)
    POST   /api/v1/approvals/{id}/approve        approve, optionally with
                                                 edited arguments (an
                                                 approver), "always allow"
                                                 (the person, for a command
                                                 on their device) and a note
    POST   /api/v1/approvals/{id}/reject         reject, with an optional note
    GET    /api/v1/approvals/metrics?days=30     how many were approved,
                                                 rejected, expired; how long a
                                                 decision took
    GET    /api/v1/approvals/approvers           who approves, where
    POST   /api/v1/approvals/approvers           assign an approver to a
                                                 project or agent
    DELETE /api/v1/approvals/approvers/{id}      remove one

    Until a project has approvers, the organization's own admins approve
    there. A command on a person's own device is theirs to decide; an
    organization ``approve`` rule then adds its approvers after them. A
    decision writes its Audit row first and resumes the turn as its person;
    the approved calls run, the rejected ones are refused.

Dependencies:
    - motet.core.oversight.approvals: the requests, deciding, who decides
    - motet.core.privacy.access: the check and its access row
    - motet.core.privacy.grants: approver grants

Usage:
    curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/approvals/$ID/approve \\
        -d '{"note": "Looks right"}'

Notes:
    - The admin side is the organization's own ``tenant-admin``s; approvers
      may be any member. Platform staff neither read nor decide requests.
    - The person's own reads of a pending request record it as shown
      (``mark_seen``), so their device is not told about it too.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, TypeVar

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ....core.oversight.approvals import (
    NOTE_MAX_CHARS, VIEW_ACTION, Approval, ApprovalError, ApprovalErrorCode, Decision, Status, approver_grant_for,
    can_decide, decide, get_approval_record, mark_seen, open_calls,
)
from ....core.oversight.call_summary import summary_of
from ....core.types import Principal
from ..shared.auth import get_current_principal, require_tenant_admin
from ..shared.records_changed import publishes
from ..shared.identity import get_principal_context
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals
from ..shared.scope import ManageAppScope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"])

T = TypeVar("T")
_STATUS = {ApprovalErrorCode.NOT_FOUND: 404, ApprovalErrorCode.NOT_PENDING: 409, ApprovalErrorCode.NOT_APPROVER: 403,
           ApprovalErrorCode.INVALID: 422}
_ERRORS: Dict[int | str, Dict[str, str]] = {
    403: {"description": "Not an approver of this request, or not one of the organization's admins"},
    404: {"description": "No such request or approver"},
    409: {"description": "The request is already decided"},
    422: {"description": "Invalid edits or scope"},
    503: {"description": "The Audit record or the catalog could not be written or read; nothing changed"},
}
APPROVER_ASSIGNED = "approver.assigned"
APPROVER_REMOVED = "approver.removed"


class ApprovalView(BaseModel):
    """One request: whose turn, which tools, where it stands. No arguments."""

    approval_id: str = Field(..., description="The request's id (its Audit rows carry it as grant_id)")
    principal_id: str = Field(..., description="Whose turn waits")
    project_id: str = Field("", description="The turn's project")
    agent_id: str = Field("", description="The turn's agent")
    conversation_id: str = Field("", description="The turn's conversation")
    tool_names: List[str] = Field(default_factory=list, description="The tools waiting for approval")
    status: str = Field(..., description="pending, approved, rejected or expired")
    created_at: datetime = Field(..., description="When the turn started waiting")
    expires_at: datetime = Field(..., description="When it expires as a refusal unless decided")
    decided_by: Optional[str] = Field(None, description="Who decided (system: expiry)")
    decided_at: Optional[datetime] = Field(None, description="When")
    decision_note: str = Field("", description="The approver's note")
    edited: bool = Field(False, description="Whether the approver changed the arguments")
    resume_task_id: Optional[str] = Field(None, description="The task the turn resumed under")
    waits: str = Field("turn", description="What it holds up: turn, subagent (its parent turn waits too) or workflow")
    root_conversation_id: str = Field("", description="The conversation the person sees")
    deciders: str = Field("approvers", description="Who decides: approvers; person_or_approvers (a workflow step its "
                                                  "author asked to confirm); person (a command on their own device); "
                                                  "person_then_approvers (the person, then the approvers)")
    awaits_person: bool = Field(False, description="Only the person whose turn it is decides it now")
    person_decided_by: Optional[str] = Field(None, description="The person's approval, while the approvers decide next")
    person_decided_at: Optional[datetime] = Field(None, description="When the person approved")
    can_decide: bool = Field(False, description="Whether the caller decides it")
    yours: bool = Field(False, description="Whether it is the caller's own turn")


class ApprovalCommand(BaseModel):
    """What a waiting command on the person's device carries besides its arguments."""

    device_id: str = Field("", description="The device it runs on")
    escalate: bool = Field(False, description="It runs outside the device's sandbox")
    reason: str = Field("", description="The agent's reason for running it outside the sandbox")
    asks: List[str] = Field(default_factory=list, description="Why it asks")
    suggested_patterns: List[str] = Field(default_factory=list,
                                          description="What \"always allow\" saves as the person's rules for the device")


class ApprovalAsk(BaseModel):
    """The conversation a waiting ask names."""

    title: str = Field("", description="Its title, as Motet's record holds it",
                       json_schema_extra={"example": "Quarterly numbers"})


class ApprovalSummaryLine(BaseModel):
    """One labelled line of a call's description."""

    label: str = Field(..., description="What the line says", json_schema_extra={"example": "Runs"})
    text: str = Field(..., description="Its value", json_schema_extra={"example": "Weekdays at 9:00 AM (UTC time)"})
    time: str = Field("", description="When the value is an instant, that instant as ISO 8601, to show in the "
                                      "reader's own time")


class ApprovalSummary(BaseModel):
    """A waiting call in words, built from its arguments."""

    title: str = Field(..., description="What the call does", json_schema_extra={"example": "Schedule a task"})
    lines: List[ApprovalSummaryLine] = Field(default_factory=list, description="What it runs, when and how often")


class ApprovalCall(BaseModel):
    """One call of the waiting step."""

    tool_call_id: str = Field(..., description="The call's id; edits name it")
    tool_name: str = Field(..., description="The tool it runs")
    parameters: Dict[str, Any] = Field(default_factory=dict, description="Its arguments, as the agent wrote them")
    gated: bool = Field(..., description="Whether it waits for approval (the others run when the turn resumes)")
    shell: Optional[ApprovalCommand] = Field(None, description="For a command on the person's device: its device, "
                                                               "why it asks, and what always allowing it saves")
    ask: Optional[ApprovalAsk] = Field(None, description="For core.ask_agent asking another of the person's "
                                                        "conversations: which one")
    summary: Optional[ApprovalSummary] = Field(None, description="The call in words, for a tool that describes "
                                                                 "its calls; its arguments stay in parameters")


class ApprovalDetail(BaseModel):
    """A request with its calls, for its person and its approvers."""

    approval: ApprovalView = Field(..., description="The request")
    calls: List[ApprovalCall] = Field(default_factory=list, description="The step's calls")


class ApprovalList(BaseModel):
    """Requests, pending first, then newest."""

    approvals: List[ApprovalView] = Field(default_factory=list, description="The requests")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names of the people listed")


class ApproveRequest(BaseModel):
    """An approval, optionally with edited arguments or "always allow"."""

    edits: Dict[str, Dict[str, Any]] = Field(default_factory=dict,
                                             description="New arguments by tool_call_id, for calls waiting for approval "
                                                         "(an approver; never a command the person decides)")
    remember: bool = Field(False, description="The person, for a command on their device: also allow its pattern "
                                              "there from now on (the request's suggested_patterns)")
    note: str = Field("", max_length=NOTE_MAX_CHARS, description="A note the agent and the record keep")


class RejectRequest(BaseModel):
    """A rejection."""

    note: str = Field("", max_length=NOTE_MAX_CHARS, description="Why; the agent reads it with the refusal")


class ApprovalMetrics(BaseModel):
    """How approvals went in a window."""

    days: int = Field(..., description="The window, in days")
    approved: int = Field(0, description="Approved")
    rejected: int = Field(0, description="Rejected")
    expired: int = Field(0, description="Expired without a decision")
    pending: int = Field(0, description="Waiting now")
    approval_rate: Optional[float] = Field(None, description="Approved of those decided or expired, 0 to 1")
    median_seconds: Optional[float] = Field(None, description="Median time to a decision")
    p90_seconds: Optional[float] = Field(None, description="90th percentile time to a decision")


class ApproverView(BaseModel):
    """One approver assignment."""

    grant_id: str = Field(..., description="The assignment's id")
    principal_id: str = Field(..., description="The approver")
    project_id: Optional[str] = Field(None, description="The project; null for every project")
    agent_id: Optional[str] = Field(None, description="The agent; null for every agent")
    assigned_by: str = Field("", description="Who assigned them")
    assigned_at: datetime = Field(..., description="When")


class ApproverList(BaseModel):
    """The organization's approvers."""

    approvers: List[ApproverView] = Field(default_factory=list, description="Assignments")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names of the people listed")


class ApproverCreate(BaseModel):
    """An approver to assign."""

    principal_id: str = Field(..., description="The member who approves")
    project_id: Optional[str] = Field(None, description="A project; omitted for every project")
    agent_id: Optional[str] = Field(None, description="An agent; omitted for every agent")


def _is_own_admin(principal: Principal, tenant_id: str) -> bool:
    from ....core.distributed.tenant_keys import normalize_tenant_id
    from ....core.security.platform_roles import TENANT_ADMIN_ROLE

    return normalize_tenant_id(principal.tenant_id) == tenant_id and TENANT_ADMIN_ROLE in set(principal.roles or [])


def _view(approval: Approval, principal: Principal, *, decides: bool) -> ApprovalView:
    return ApprovalView(
        approval_id=approval.approval_id, principal_id=approval.principal_id, project_id=approval.project_id,
        agent_id=approval.agent_id, conversation_id=approval.conversation_id, tool_names=list(approval.tool_names),
        status=approval.status.value, created_at=approval.created_at, expires_at=approval.expires_at,
        decided_by=approval.decided_by, decided_at=approval.decided_at, decision_note=approval.decision_note,
        edited=approval.edited, resume_task_id=approval.resume_task_id, waits=approval.waits,
        root_conversation_id=approval.root_conversation_id, deciders=approval.deciders,
        awaits_person=approval.awaits_person, person_decided_by=approval.person_decided_by,
        person_decided_at=approval.person_decided_at, can_decide=decides and approval.pending,
        yours=approval.principal_id == principal.id)


async def _run(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except ApprovalError as refused:
        raise HTTPException(status_code=_STATUS[refused.code], detail=refused.message)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("approvals_failed", error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="Approvals could not be read or changed right now")


def _caller(principal: Principal) -> tuple[str, bool]:
    _project, tenant_id, _person = get_principal_context(principal)
    return tenant_id, _is_own_admin(principal, tenant_id)


@router.get("", response_model=ApprovalList, summary="List approval requests",
            responses={200: {"description": "The requests"}, **_ERRORS})
async def list_approvals(
    mine: bool = Query(False, description="Only your own turns' requests"),
    conversation_id: Optional[str] = Query(None, description="Only this conversation's (with mine)"),
    status: Optional[str] = Query(None, description="pending, approved, rejected or expired"),
    principal: Principal = Depends(get_current_principal),
) -> ApprovalList:
    """Your own requests, or the requests you decide (an admin of the organization: all of them)."""
    tenant_id, admin = _caller(principal)
    wanted = Status(status) if status in {s.value for s in Status} else None

    def _list() -> List[ApprovalView]:
        record = get_approval_record()
        if mine:
            rows = record.list(tenant_id, status=wanted, principal_id=principal.id, conversation_id=conversation_id)
            mark_seen(tenant_id, [a.approval_id for a in rows if a.pending and a.awaits_person])
            return [_view(a, principal, decides=can_decide(a, principal_id=principal.id, own_tenant_admin=admin))
                    for a in rows]
        out = []
        for a in record.list(tenant_id, status=wanted):
            decides = can_decide(a, principal_id=principal.id, own_tenant_admin=admin)
            if decides or admin:
                out.append(_view(a, principal, decides=decides))
        return out

    views = await _run(_list)
    names = await resolve_principals([tenant_id], {v.principal_id for v in views} | {v.decided_by for v in views
                                                                                      if v.decided_by})
    return ApprovalList(approvals=views, principals=names)


def _read(principal: Principal, approval: Approval, admin: bool) -> ApprovalDetail:
    from ....core.privacy.access import Item, ItemKind, Reader, content_access, record_access
    from ....core.tenancy.tenant_registry import TenantRegistry

    decides = can_decide(approval, principal_id=principal.id, own_tenant_admin=admin)
    view = _view(approval, principal, decides=decides)
    if approval.principal_id != principal.id:
        if not decides:
            if not admin:
                raise ApprovalError(ApprovalErrorCode.NOT_FOUND, "No such approval request")
            return ApprovalDetail(approval=view)  # an admin who does not decide it sees its metadata
        reader = Reader(principal_id=principal.id, project_id=approval.project_id, admin=admin)
        item = Item(ItemKind.ACTION, approval.approval_id, approval.principal_id, approval.tenant_id,
                    approval.project_id or "default", agent_id=approval.agent_id or None)
        setting = TenantRegistry().get_tenant(approval.tenant_id).admin_data_access
        access = content_access(reader, item, setting=setting, grants=[approver_grant_for(approval, principal.id)])
        record_access(access, reader, item, action=VIEW_ACTION)
    elif approval.pending and approval.awaits_person:
        mark_seen(approval.tenant_id, [approval.approval_id])
    calls = [ApprovalCall(tool_call_id=str(c.get("tool_call_id") or ""), tool_name=str(c.get("tool_name") or ""),
                          parameters=dict(c.get("parameters") or {}), gated=bool(c.get("gated")),
                          shell=ApprovalCommand(**c["shell"]) if isinstance(c.get("shell"), dict) else None,
                          ask=ApprovalAsk(**c["ask"]) if isinstance(c.get("ask"), dict) else None,
                          summary=ApprovalSummary(**said) if (said := summary_of(c)) else None)
             for c in open_calls(approval)]
    return ApprovalDetail(approval=view, calls=calls)


@router.get("/metrics", response_model=ApprovalMetrics, summary="How approvals went",
            responses={200: {"description": "The counts and times"}, **_ERRORS})
async def approval_metrics(days: int = Query(30, ge=1, le=365, description="The window, in days"),
                           principal: Principal = Depends(get_current_principal)) -> ApprovalMetrics:
    """Approved, rejected and expired requests in the window, and how long a decision took (the organization's admins)."""
    tenant_id, admin = _caller(principal)
    if not admin:
        raise HTTPException(status_code=403, detail="Approval metrics are for the organization's admins")
    since = datetime.now(timezone.utc) - timedelta(days=days)
    m = await _run(get_approval_record().metrics, tenant_id, since=since)
    closed = m.approved + m.rejected + m.expired
    return ApprovalMetrics(days=days, approved=m.approved, rejected=m.rejected, expired=m.expired, pending=m.pending,
                           approval_rate=(m.approved / closed) if closed else None, median_seconds=m.median_seconds,
                           p90_seconds=m.p90_seconds)


def _approver_view(grant: Any) -> ApproverView:
    return ApproverView(grant_id=grant.grant_id, principal_id=grant.holder_id, project_id=grant.project_id,
                        agent_id=grant.agent_id, assigned_by=grant.granted_by, assigned_at=grant.starts_at)


def _audit_approver(command_type: str, tenant_id: str, actor: str, grant: Any) -> None:
    from ....core.audit.events import record_api_action

    where = f"project {grant.project_id}" if grant.project_id else "every project"
    agent = f", agent {grant.agent_id}" if grant.agent_id else ""
    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": command_type, "task_id": f"approvers:{tenant_id}",
        "tenant_id": tenant_id, "principal_id": actor, "project_id": grant.project_id,
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), "subject_id": grant.holder_id,
        "grant_id": grant.grant_id, "detail": f"approver in {where}{agent}",
    }, strict=True)


@router.get("/approvers", response_model=ApproverList, summary="List approvers",
            responses={200: {"description": "The approvers"}, **_ERRORS})
async def list_approvers(scope: ManageAppScope = Depends(get_manage_app_scope),
                         principal: Principal = Depends(get_current_principal)) -> ApproverList:
    """The organization's approvers and where they approve."""
    from ....core.privacy.grants import GrantKind, get_grant_record

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    now = datetime.now(timezone.utc)

    def _list() -> List[Any]:
        return [g for g in get_grant_record().list_kind(tenant_id, GrantKind.APPROVER, ended_since=now) if g.active(now)]

    grants = await _run(_list)
    names = await resolve_principals([tenant_id], {g.holder_id for g in grants} | {g.granted_by for g in grants})
    return ApproverList(approvers=[_approver_view(g) for g in grants], principals=names)


@router.post("/approvers", dependencies=[Depends(publishes("policy"))], response_model=ApproverView, summary="Assign an approver",
             responses={200: {"description": "The assignment"}, **_ERRORS})
async def assign_approver(body: ApproverCreate, scope: ManageAppScope = Depends(get_manage_app_scope),
                          principal: Principal = Depends(get_current_principal)) -> ApproverView:
    """Make a member an approver for a project, an agent or the whole organization (written to Audit first)."""
    from ....core.privacy.grants import Grant, GrantKind, get_grant_record

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    if not body.principal_id.strip():
        raise HTTPException(status_code=422, detail="Name the member who approves")
    grant = Grant(grant_id=str(uuid.uuid4()), tenant_id=tenant_id, kind=GrantKind.APPROVER,
                  holder_id=body.principal_id.strip(), granted_by=principal.id, starts_at=datetime.now(timezone.utc),
                  name="approver", project_id=(body.project_id or "").strip() or None,
                  agent_id=(body.agent_id or "").strip() or None)

    def _assign() -> None:
        _audit_approver(APPROVER_ASSIGNED, tenant_id, principal.id, grant)
        get_grant_record().create(grant)

    await _run(_assign)
    return _approver_view(grant)


@router.delete("/approvers/{grant_id}", dependencies=[Depends(publishes("policy"))], response_model=ApproverView, summary="Remove an approver",
               responses={200: {"description": "The assignment, ended"}, **_ERRORS})
async def remove_approver(grant_id: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                          principal: Principal = Depends(get_current_principal)) -> ApproverView:
    """End an approver assignment now (written to Audit first)."""
    from ....core.privacy.grants import GrantKind, get_grant_record

    tenant_id = require_tenant_admin(principal, scope.tenant_id)

    def _remove() -> Any:
        record = get_grant_record()
        grant = record.get(tenant_id, grant_id)
        if grant is None or grant.kind != GrantKind.APPROVER or not grant.active(datetime.now(timezone.utc)):
            raise ApprovalError(ApprovalErrorCode.NOT_FOUND, "No such approver")
        _audit_approver(APPROVER_REMOVED, tenant_id, principal.id, grant)
        record.end(tenant_id, grant_id, datetime.now(timezone.utc))
        return grant

    return _approver_view(await _run(_remove))


@router.get("/{approval_id}", response_model=ApprovalDetail, summary="Open an approval request",
            responses={200: {"description": "The request and its calls"}, **_ERRORS})
async def get_approval(approval_id: str, principal: Principal = Depends(get_current_principal)) -> ApprovalDetail:
    """A request with its calls and arguments, for its person and its approvers (an approver's read is recorded)."""
    tenant_id, admin = _caller(principal)

    def _get() -> ApprovalDetail:
        approval = get_approval_record().get(tenant_id, approval_id)
        if approval is None:
            raise ApprovalError(ApprovalErrorCode.NOT_FOUND, "No such approval request")
        return _read(principal, approval, admin)

    return await _run(_get)


def _decide(principal: Principal, approval_id: str, decision: Decision, edits: Dict[str, Dict[str, Any]],
            note: str, remember: bool = False) -> Approval:
    tenant_id, admin = _caller(principal)
    approval = get_approval_record().get(tenant_id, approval_id)
    if approval is None:
        raise ApprovalError(ApprovalErrorCode.NOT_FOUND, "No such approval request")
    if not can_decide(approval, principal_id=principal.id, own_tenant_admin=admin):
        raise ApprovalError(ApprovalErrorCode.NOT_APPROVER, "You do not approve this request")
    return decide(tenant_id, approval_id, decision, actor=principal.id, edits=edits or None, note=note,
                  remember=remember)


@router.post("/{approval_id}/approve", response_model=ApprovalView, summary="Approve a request",
             responses={200: {"description": "Approved; the turn resumes (or, the person's approval of a request "
                                             "the approvers decide next, it waits for them)"}, **_ERRORS})
async def approve(approval_id: str, body: ApproveRequest,
                  principal: Principal = Depends(get_current_principal)) -> ApprovalView:
    """Approve the waiting calls, optionally with edited arguments or "always allow"; the turn resumes and they run."""
    decided = await _run(_decide, principal, approval_id, Decision.APPROVE, body.edits, body.note, body.remember)
    return _view(decided, principal, decides=False)


@router.post("/{approval_id}/reject", response_model=ApprovalView, summary="Reject a request",
             responses={200: {"description": "Rejected; the turn resumes without them"}, **_ERRORS})
async def reject(approval_id: str, body: RejectRequest,
                 principal: Principal = Depends(get_current_principal)) -> ApprovalView:
    """Reject the waiting calls; the turn resumes and the agent is told they did not run."""
    decided = await _run(_decide, principal, approval_id, Decision.REJECT, {}, body.note)
    return _view(decided, principal, decides=False)


__all__ = ["router"]
