"""
Motet - Tool policy API

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    An organization's rules for its agents' tools, for its admins, and what
    applies to a member in their project.

    GET    /api/v1/tool-policy/rules             the organization's rules
    POST   /api/v1/tool-policy/rules             add a rule: a tool, a group
                                                 (mcp.github.*) or every tool
                                                 (*); a project or all; an agent
                                                 or all; allow, approve or deny;
                                                 on core.device_shell, a
                                                 command pattern and ask too
    DELETE /api/v1/tool-policy/rules/{rule_id}   remove a rule
    GET    /api/v1/tool-policy/provider-tools    whether agents may use the
                                                 model provider's own tools
                                                 (denied by default), and
                                                 every setting
    PUT    /api/v1/tool-policy/provider-tools    deny or allow them for the
                                                 organization, a project, an
                                                 agent
    DELETE /api/v1/tool-policy/provider-tools/{setting_id}
                                                 remove a setting
    GET    /api/v1/tool-policy/notice            what applies in the caller's
                                                 project: the tools that need
                                                 approval and who approves, the
                                                 tools denied

    The strictest matching rule wins; a tool no rule matches is allowed. A
    rule on ``core.device_shell`` with a ``command`` pattern (``git push *``)
    applies to the commands it matches on people's devices: ``ask`` waits
    for the person whose device it is, ``approve`` for them and then the
    approvers, ``deny`` refuses it, whatever the person's own rules say. A
    change writes its Audit row first (``tool_policy.rule_added``,
    ``tool_policy.rule_removed``, ``provider_tools.setting_set``,
    ``provider_tools.setting_removed``) and reaches the seats within
    seconds. Provider tools (the provider's own web search) run outside
    Motet: denied, agents use Motet's tools and every gate applies; allowed,
    the rules still apply by name before the request, and after it each
    call is recorded and checked, flag only.

Dependencies:
    - motet.core.oversight.tool_policy: the rules, their record and projection
    - motet.core.oversight.approvals: who approves
    - motet.core.oversight.provider_tools: the provider tools setting

Usage:
    curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/tool-policy/rules \\
        -d '{"tool": "mcp.github.*", "effect": "approve", "project_id": "default"}'

Notes:
    - Rule changes are for the organization's admins (and platform admins
      naming it); the notice is for any member.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Callable, Dict, List, Literal, Optional, TypeVar

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ....core.oversight.tool_policy import (
    NOTE_MAX_CHARS, Effect, ToolPolicyError, ToolRule, add_rule, get_tool_rule_record, remove_rule,
)
from ....core.types import Principal
from ..shared.auth import get_current_principal, require_tenant_admin
from ..shared.records_changed import publishes
from ..shared.identity import get_principal_context
from ..shared.models import PrincipalLabel
from ..shared.principals import resolve_principals
from ..shared.scope import ManageAppScope, get_manage_app_scope

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/tool-policy", tags=["tool-policy"])

T = TypeVar("T")
_ERRORS: Dict[int | str, Dict[str, str]] = {
    403: {"description": "Not an admin of the organization"},
    404: {"description": "No such rule"},
    409: {"description": "A rule for that tool, project and agent exists"},
    422: {"description": "Invalid tool pattern or effect"},
    503: {"description": "The Audit record or the catalog could not be written or read; nothing changed"},
}


class ToolRuleView(BaseModel):
    """One rule of the organization's tool policy."""

    rule_id: str = Field(..., description="The rule's id")
    tool: str = Field(..., description="A tool, a group (prefix.*) or every tool (*)",
                      json_schema_extra={"example": "mcp.github.*"})
    effect: Literal["allow", "ask", "approve", "deny"] = Field(..., description="What the rule does to the tools it "
                                                                                 "names (ask: command rules only)")
    command: Optional[str] = Field(None, description="A command pattern on core.device_shell: the rule applies to the "
                                                     "commands it matches; null for a rule on the tool",
                                   json_schema_extra={"example": "git push *"})
    project_id: Optional[str] = Field(None, description="The project it applies in; null for every project")
    agent_id: Optional[str] = Field(None, description="The agent it applies to; null for every agent")
    note: str = Field("", description="Why the admin added it")
    created_by: str = Field("", description="Who added it")
    created_at: datetime = Field(..., description="When it was added")


class ToolRuleList(BaseModel):
    """The organization's rules and the names of the admins who added them."""

    rules: List[ToolRuleView] = Field(default_factory=list, description="Rules by tool, project and agent")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names of the people listed")


class ToolRuleCreate(BaseModel):
    """A rule to add."""

    tool: str = Field(..., description="A tool, a group (prefix.*) or every tool (*)",
                      json_schema_extra={"example": "mcp.github.create_issue"})
    effect: Literal["allow", "ask", "approve", "deny"] = Field(
        ..., description="allow, approve (needs approval) or deny; with a command, also ask (the person decides)")
    command: Optional[str] = Field(None, max_length=200,
                                   description="With tool core.device_shell: a command pattern the rule applies to "
                                               "(words, a last * for any further words)",
                                   json_schema_extra={"example": "git push *"})
    project_id: Optional[str] = Field(None, description="A project; omitted for every project")
    agent_id: Optional[str] = Field(None, description="An agent; omitted for every agent")
    note: str = Field("", max_length=NOTE_MAX_CHARS, description="Why (shown with the rule)")


class ToolNotice(BaseModel):
    """What the organization's tool policy means in the caller's project."""

    approval_tools: List[str] = Field(default_factory=list, description="Tools and groups that need approval here")
    denied_tools: List[str] = Field(default_factory=list, description="Tools and groups the agents may not use here")
    approvers: str = Field("", description="Who approves, in words")
    approval_text: Optional[str] = Field(None, description="The sentence a chat shows, when anything needs approval")
    denied_text: Optional[str] = Field(None, description="The sentence a chat shows, when any tool is turned off")


def _view(rule: ToolRule) -> ToolRuleView:
    return ToolRuleView(rule_id=rule.rule_id, tool=rule.tool, effect=rule.effect.value, command=rule.command or None,
                        project_id=rule.project_id or None, agent_id=rule.agent_id or None, note=rule.note,
                        created_by=rule.created_by, created_at=rule.created_at)


async def _run(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except ToolPolicyError as refused:
        status = 409 if "exists" in str(refused) else 422
        raise HTTPException(status_code=status, detail=str(refused))
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("tool_policy_change_failed", error=str(exc), error_type=type(exc).__name__, exc_info=True)
        raise HTTPException(status_code=503, detail="The tool policy could not be changed right now")


@router.get("/rules", response_model=ToolRuleList, summary="List the organization's tool rules",
            responses={200: {"description": "The rules"}, **_ERRORS})
async def list_rules(scope: ManageAppScope = Depends(get_manage_app_scope),
                     principal: Principal = Depends(get_current_principal)) -> ToolRuleList:
    """The organization's rules for its agents' tools."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    rules = await _run(get_tool_rule_record().list, tenant_id)
    names = await resolve_principals([tenant_id], {r.created_by for r in rules if r.created_by})
    return ToolRuleList(rules=[_view(r) for r in rules], principals=names)


@router.post("/rules", dependencies=[Depends(publishes("policy"))], response_model=ToolRuleView, summary="Add a tool rule",
             responses={200: {"description": "The rule, added"}, **_ERRORS})
async def create_rule(body: ToolRuleCreate, scope: ManageAppScope = Depends(get_manage_app_scope),
                      principal: Principal = Depends(get_current_principal)) -> ToolRuleView:
    """Add a rule (written to Audit first); the seats apply it within seconds."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    rule = await _run(add_rule, tenant_id, tool=body.tool, effect=Effect(body.effect), actor=principal.id,
                      project_id=body.project_id or "", agent_id=body.agent_id or "", note=body.note,
                      command=body.command or "")
    return _view(rule)


@router.delete("/rules/{rule_id}", dependencies=[Depends(publishes("policy"))], response_model=ToolRuleView, summary="Remove a tool rule",
               responses={200: {"description": "The rule, removed"}, **_ERRORS})
async def delete_rule(rule_id: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                      principal: Principal = Depends(get_current_principal)) -> ToolRuleView:
    """Remove a rule (written to Audit first)."""
    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    removed = await _run(remove_rule, tenant_id, rule_id, actor=principal.id)
    if removed is None:
        raise HTTPException(status_code=404, detail="No such rule")
    return _view(removed)


class ProviderToolSettingView(BaseModel):
    """Whether agents in a scope may use the model provider's own tools."""

    setting_id: str = Field(..., description="The setting's id")
    mode: str = Field(..., description="denied or allowed")
    project_id: Optional[str] = Field(None, description="The project; null for every project")
    agent_id: Optional[str] = Field(None, description="The agent; null for every agent")
    created_by: str = Field("", description="Who set it")
    created_at: datetime = Field(..., description="When")


class ProviderToolSettings(BaseModel):
    """The organization's provider tools setting."""

    mode: str = Field(..., description="denied or allowed, for the organization where no narrower setting applies")
    default_mode: str = Field("denied", description="The mode with no setting at all")
    settings: List[ProviderToolSettingView] = Field(default_factory=list, description="Every setting, by scope")
    principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="Names of the people listed")


class ProviderToolSettingPut(BaseModel):
    """Whether agents in a scope may use the model provider's own tools."""

    mode: Literal["denied", "allowed"] = Field(..., description="denied (agents use Motet's tools; every gate "
                                                                "applies) or allowed (faster; recorded and checked "
                                                                "after they run, flag only)")
    project_id: Optional[str] = Field(None, description="A project; omitted for every project")
    agent_id: Optional[str] = Field(None, description="An agent; omitted for every agent")


def _provider_view(s: Any) -> ProviderToolSettingView:
    return ProviderToolSettingView(setting_id=s.setting_id, mode=s.mode.value, project_id=s.project_id or None,
                                   agent_id=s.agent_id or None, created_by=s.created_by, created_at=s.created_at)


@router.get("/provider-tools", response_model=ProviderToolSettings, summary="Whether agents may use provider tools",
            responses={200: {"description": "The setting"}, **_ERRORS})
async def get_provider_tools(scope: ManageAppScope = Depends(get_manage_app_scope),
                             principal: Principal = Depends(get_current_principal)) -> ProviderToolSettings:
    """The organization's mode for the model provider's own tools, and every setting by scope."""
    from ....core.oversight.provider_tools import DEFAULT_MODE, get_provider_tool_setting_record, mode_for

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    settings = await _run(get_provider_tool_setting_record().list, tenant_id)
    org = mode_for([s for s in settings if not s.project_id and not s.agent_id], None, None)
    names = await resolve_principals([tenant_id], {s.created_by for s in settings if s.created_by})
    return ProviderToolSettings(mode=org.value, default_mode=DEFAULT_MODE.value,
                                settings=[_provider_view(s) for s in settings], principals=names)


@router.put("/provider-tools", dependencies=[Depends(publishes("policy"))], response_model=ProviderToolSettingView, summary="Deny or allow provider tools",
            responses={200: {"description": "The setting"}, **_ERRORS})
async def set_provider_tools(body: ProviderToolSettingPut, scope: ManageAppScope = Depends(get_manage_app_scope),
                             principal: Principal = Depends(get_current_principal)) -> ProviderToolSettingView:
    """Deny or allow the model provider's own tools for the organization, a project or an agent (Audit first)."""
    from ....core.oversight.provider_tools import ProviderToolMode, put_setting

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    stored = await _run(put_setting, tenant_id, mode=ProviderToolMode(body.mode), actor=principal.id,
                        project_id=body.project_id or "", agent_id=body.agent_id or "")
    return _provider_view(stored)


@router.delete("/provider-tools/{setting_id}", dependencies=[Depends(publishes("policy"))], response_model=ProviderToolSettingView,
               summary="Remove a provider tools setting",
               responses={200: {"description": "The setting, removed"}, **_ERRORS})
async def delete_provider_tools(setting_id: str, scope: ManageAppScope = Depends(get_manage_app_scope),
                                principal: Principal = Depends(get_current_principal)) -> ProviderToolSettingView:
    """Remove a setting (Audit first); the scope falls back to a wider one, or denied."""
    from ....core.oversight.provider_tools import remove_setting

    tenant_id = require_tenant_admin(principal, scope.tenant_id)
    removed = await _run(remove_setting, tenant_id, setting_id, actor=principal.id)
    if removed is None:
        raise HTTPException(status_code=404, detail="No such setting")
    return _provider_view(removed)


def _notice(tenant_id: str, project_id: str) -> ToolNotice:
    from ....core.oversight.tool_policy import oversight_notice

    n = oversight_notice(tenant_id, project_id)
    return ToolNotice(approval_tools=list(n.approval_tools), denied_tools=list(n.denied_tools), approvers=n.approvers,
                      approval_text=n.approval_text, denied_text=n.denied_text)


@router.get("/notice", response_model=ToolNotice, summary="What the tool policy means in your project",
            responses={200: {"description": "The notice"}, **_ERRORS})
async def tool_notice(principal: Principal = Depends(get_current_principal)) -> ToolNotice:
    """The tools that need approval or are denied in your project, and who approves."""
    project_id, tenant_id, _person = get_principal_context(principal)
    return await _run(_notice, tenant_id, project_id)


__all__ = ["router"]
