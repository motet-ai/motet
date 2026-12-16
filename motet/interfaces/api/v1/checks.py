"""
Motet - Machine checks API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    The organization's machine checks: how each runs, and what they found.

    GET    /api/v1/checks/settings          each check's mode for the
                                            organization, and every setting
    PUT    /api/v1/checks/settings          set a check to off, flag or
                                            block for the organization, a
                                            project, an agent
    DELETE /api/v1/checks/settings/{id}     remove a setting (the scope
                                            falls back to a wider one or the
                                            default)
    GET    /api/v1/checks/flags             what the checks found, newest
                                            first: an admin's are the
                                            organization's, a reviewer's
                                            those in their projects, a
                                            member's their own

    Checks: ``secrets`` and ``personal_data`` (patterns, on tool calls'
    arguments and replies; flag by default) and ``tool_injection`` (a small
    model call on untrusted tools' results; off by default). A flag is
    metadata only: the check, its verdict, the categories, where it looked
    and the turn. Setting changes write their Audit row first.

Dependencies:
    - motet.core.oversight.checks: the settings, their record, the outcomes
    - motet.core.privacy.grants: reviewer grants

Usage:
    curl -X PUT -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/checks/settings \\
        -d '{"check": "secrets", "mode": "block"}'

Notes:
    - A reply is always flagged, never blocked: it has already streamed.
    - Opening a flagged turn's content goes through the action record (its
      entries for the turn) or a case; flags themselves carry no content.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Callable, Dict, List, Literal, Optional, TypeVar

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ....core.oversight.checks import (
    DEFAULT_MODES, Check, CheckSetting, Mode, get_check_setting_record, list_outcomes, mode_for, put_setting,
    remove_setting,
)
from ....core.types import Principal
from ..shared.auth import get_current_principal, is_tenant_admin, require_tenant_access, require_tenant_admin
from ..shared.records_changed import publishes
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals
from ..shared.scope import ManageAppScope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/checks", tags=["checks"])

T = TypeVar("T")
_ERRORS: Dict[int | str, Dict[str, str]] = {
    403: {"description": "Not an admin of the organization"},
    404: {"description": "No such setting"},
    422: {"description": "Unknown check or mode"},
    503: {"description": "The Audit record, the catalog or the check record could not be written or read"},
}

CHECK_DESCRIPTIONS: Dict[Check, str] = {
    Check.SECRETS: "Keys, tokens and private keys in tool calls' arguments and replies",
    Check.PERSONAL_DATA: "Card numbers, social security numbers and IBANs in tool calls' arguments and replies",
    Check.TOOL_INJECTION: ("Instructions aimed at the agent in what MCP servers, bundles and web and file tools return, "
                            "and in what a workspace's code returns while it acts as a person"),
}


class CheckSettingView(BaseModel):
    """One setting: how a check runs in a scope."""

    setting_id: str = Field(..., description="The setting's id")
    check: str = Field(..., description="secrets, personal_data or tool_injection")
    mode: str = Field(..., description="off, flag or block")
    project_id: Optional[str] = Field(None, description="The project; null for every project")
    agent_id: Optional[str] = Field(None, description="The agent; null for every agent")
    created_by: str = Field("", description="Who set it")
    created_at: datetime = Field(..., description="When")


class CheckSummary(BaseModel):
    """A check and its mode for the organization as a whole."""

    check: str = Field(..., description="The check")
    description: str = Field(..., description="What it looks for")
    mode: str = Field(..., description="Its mode where no narrower setting applies")
    default_mode: str = Field(..., description="Its mode with no setting at all")


class CheckSettingsList(BaseModel):
    """The organization's checks and settings."""

    checks: List[CheckSummary] = Field(default_factory=list, description="Each check, organization-wide")
    settings: List[CheckSettingView] = Field(default_factory=list, description="Every setting, by check and scope")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names of the people listed")


class CheckSettingPut(BaseModel):
    """How to run a check in a scope."""

    check: Literal["secrets", "personal_data", "tool_injection"] = Field(..., description="The check")
    mode: Literal["off", "flag", "block"] = Field(..., description="off, flag (record a hit) or block (also stop "
                                                                   "the call or withhold the result)")
    project_id: Optional[str] = Field(None, description="A project; omitted for every project")
    agent_id: Optional[str] = Field(None, description="An agent; omitted for every agent")


class FlagView(BaseModel):
    """One hit: what a check found and where, never the content."""

    outcome_id: str = Field(..., description="The outcome's id")
    check: str = Field(..., description="The check")
    verdict: str = Field(..., description="flag, or block when the call was refused or the result withheld")
    categories: List[str] = Field(default_factory=list, description="What it found")
    location: str = Field("", description="tool_arguments, tool_result or reply")
    tool_name: str = Field("", description="The tool, for a tool call or result")
    principal_id: str = Field("", description="Whose turn it was")
    project_id: str = Field("", description="The project")
    agent_id: str = Field("", description="The agent")
    conversation_id: str = Field("", description="The conversation")
    task_id: str = Field("", description="The turn's task")
    created_at: str = Field(..., description="When")


class FlagList(BaseModel):
    """Hits, newest first."""

    flags: List[FlagView] = Field(default_factory=list, description="The hits")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names of the people listed")


async def _run(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except HTTPException:
        raise
    except ValueError as invalid:
        raise HTTPException(status_code=422, detail=str(invalid))
    except Exception as exc:
        logger.error("checks_failed", error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The checks could not be read or changed right now")


def _setting_view(s: CheckSetting) -> CheckSettingView:
    return CheckSettingView(setting_id=s.setting_id, check=s.check.value, mode=s.mode.value,
                            project_id=s.project_id or None, agent_id=s.agent_id or None, created_by=s.created_by,
                            created_at=s.created_at)


@router.get("/settings", response_model=CheckSettingsList, summary="List the checks and their settings",
            responses={200: {"description": "The checks and settings"}, **_ERRORS})
async def list_settings(scope: ManageAppScope = Depends(get_manage_app_scope),
                        principal: Principal = Depends(get_current_principal)) -> CheckSettingsList:
    """Each check's organization-wide mode, and every setting by scope."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    settings = await _run(get_check_setting_record().list, tenant_id)
    checks = [CheckSummary(check=c.value, description=CHECK_DESCRIPTIONS[c], mode=mode_for(
        [s for s in settings if not s.project_id and not s.agent_id], c, None, None).value,
        default_mode=DEFAULT_MODES[c].value) for c in Check]
    names = await resolve_principals([tenant_id], {s.created_by for s in settings if s.created_by})
    return CheckSettingsList(checks=checks, settings=[_setting_view(s) for s in settings], principals=names)


@router.put("/settings", dependencies=[Depends(publishes("policy"))], response_model=CheckSettingView, summary="Set how a check runs",
            responses={200: {"description": "The setting"}, **_ERRORS})
async def set_check(body: CheckSettingPut, scope: ManageAppScope = Depends(get_manage_app_scope),
                    principal: Principal = Depends(get_current_principal)) -> CheckSettingView:
    """Set a check to off, flag or block for the organization, a project or an agent (written to Audit first)."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    stored = await _run(put_setting, tenant_id, check=Check(body.check), mode=Mode(body.mode), actor=principal.id,
                        project_id=body.project_id or "", agent_id=body.agent_id or "")
    return _setting_view(stored)


@router.delete("/settings/{setting_id}", dependencies=[Depends(publishes("policy"))], response_model=CheckSettingView, summary="Remove a check setting",
               responses={200: {"description": "The setting, removed"}, **_ERRORS})
async def delete_check_setting(setting_id: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                               principal: Principal = Depends(get_current_principal)) -> CheckSettingView:
    """Remove a setting (written to Audit first); the scope falls back to a wider setting or the default."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    removed = await _run(remove_setting, tenant_id, setting_id, actor=principal.id)
    if removed is None:
        raise HTTPException(status_code=404, detail="No such setting")
    return _setting_view(removed)


def _list_flags(tenant_id: str, principal_id: str, admin: bool, *, project_id: Optional[str],
                person: Optional[str], conversation_id: Optional[str], check: Optional[str], before: Optional[str],
                limit: int) -> List[Dict[str, Any]]:
    filters: Dict[str, Any] = {"conversation_id": conversation_id, "check": check, "before": before, "limit": limit,
                               "project_ids": [project_id] if project_id else None}
    if admin:
        return list_outcomes(tenant_id, principal_id=person, **filters)
    from ....core.privacy.grants import GrantKind, open_grants

    grants = open_grants(tenant_id, principal_id, GrantKind.REVIEWER)
    if not grants:
        return list_outcomes(tenant_id, principal_id=principal_id, **filters)
    if filters["project_ids"] is None and all(g.project_id for g in grants):
        filters["project_ids"] = sorted({g.project_id for g in grants})
    rows = list_outcomes(tenant_id, principal_id=person, **filters)
    return [r for r in rows if r.get("principal_id") == principal_id or any(
        (g.project_id is None or g.project_id == r.get("project_id"))
        and (g.agent_id is None or g.agent_id == r.get("agent_id")) for g in grants)]


@router.get("/flags", response_model=FlagList, summary="List what the checks found",
            responses={200: {"description": "The hits, newest first"}, **_ERRORS})
async def list_flags(
    principal_id: Optional[str] = Query(None, description="Only this person's (admins and reviewers)"),
    conversation_id: Optional[str] = Query(None, description="Only this conversation's"),
    check: Optional[str] = Query(None, description="Only this check's"),
    before: Optional[str] = Query(None, description="Hits before this created_at (the next page)"),
    limit: int = Query(50, ge=1, le=200, description="At most this many"),
    scope: ManageAppScope = Depends(get_manage_app_scope),
    principal: Principal = Depends(get_current_principal),
) -> FlagList:
    """Hits as metadata: an admin's are the organization's, a reviewer's those they review, a member's their own."""
    tenant_id = require_tenant_access(principal, scope.tenant_id)
    admin = is_tenant_admin(principal, tenant_id)
    rows = await _run(_list_flags, tenant_id, principal.id, admin, project_id=scope.project_id, person=principal_id,
                      conversation_id=conversation_id, check=check, before=before, limit=limit)
    names = await resolve_principals([tenant_id], {r["principal_id"] for r in rows if r.get("principal_id")})
    flags = [FlagView(outcome_id=r["outcome_id"], check=r["check_name"], verdict=r["verdict"],
                      categories=list(r.get("categories") or []), location=r.get("location") or "",
                      tool_name=r.get("tool_name") or "", principal_id=r.get("principal_id") or "",
                      project_id=r.get("project_id") or "", agent_id=r.get("agent_id") or "",
                      conversation_id=r.get("conversation_id") or "", task_id=r.get("task_id") or "",
                      created_at=r["created_at"]) for r in rows]
    return FlagList(flags=flags, principals=names)


__all__ = ["router"]
