"""
Motet - Provider tools: whether agents may use the model provider's own tools

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    Some models can run tools themselves, inside the provider (their own
    web search). Such a tool never passes through ``core.tool_execution``,
    so the organization's oversight cannot gate it. Tenant admins choose,
    for the organization, a project, an agent, or an agent in a project
    (``catalog.provider_tool_settings``; the most specific wins):

    - ``denied`` (the default): a request made for the tenant never carries
      a provider tool. Agents use Motet's own tools for the same work
      (``core.web_search``, which asks the provider for its search inside its
      own gated call), so every gate applies.
    - ``allowed``: the provider's tools are attached, faster and with no
      per-tool code. The tool policy still applies by name before the
      request (a provider tool a rule denies or puts behind approval is not
      attached: it cannot wait for an approval); after the response, each
      provider-run call is written to the action record and its arguments
      run through the pattern checks, which can only flag: it has already
      run. Its results are not checked (providers return them in their own,
      often encrypted, form).

    Changes write an Audit row first and are projected with the oversight
    policy (``{tenant}:policy:oversight``).

Dependencies:
    - motet.core.oversight.action_record: the projection, and the action record's scopes
    - motet.core.oversight.tool_policy: the rules by name
    - motet.core.oversight.checks: the pattern checks, flag only

Usage:
    from motet.core.oversight.provider_tools import allowed_provider_tools, observe_provider_tools

    names = allowed_provider_tools("acme", "default", "core.default", ["anthropic.web_search"])
    observe_provider_tools(motet, [{"call_id": "s1", "tool_name": "anthropic.web_search", "arguments": {...}}])

Notes:
    - A provider tool's policy name is ``<provider>.<tool>``
      (``anthropic.web_search``); a rule on ``*`` or ``anthropic.*`` names it.
    - An unreadable policy denies them: the projection or the rules failing
      never attaches a provider tool.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

import structlog

from motet.core.records.slot import RecordSlot

logger = structlog.get_logger(__name__)

AUDIT_SETTING_SET = "provider_tools.setting_set"
AUDIT_SETTING_REMOVED = "provider_tools.setting_removed"
#: The command type an action record entry for a provider-run call carries.
PROVIDER_TOOL_COMMAND_TYPE = "provider_tool"


class ProviderToolMode(str, Enum):
    """Whether a request may carry the provider's own tools."""

    DENIED = "denied"
    ALLOWED = "allowed"


DEFAULT_MODE = ProviderToolMode.DENIED


@dataclass(frozen=True)
class ProviderToolSetting:
    """The mode for a scope."""

    setting_id: str
    tenant_id: str
    mode: ProviderToolMode
    project_id: str = ""
    agent_id: str = ""
    created_by: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def covers(self, project_id: Optional[str], agent_id: Optional[str]) -> bool:
        if self.project_id and self.project_id != (project_id or ""):
            return False
        return not self.agent_id or self.agent_id == (agent_id or "")

    @property
    def specificity(self) -> int:
        return (2 if self.project_id else 0) + (1 if self.agent_id else 0)

    def to_json(self) -> Dict[str, Any]:
        out = asdict(self)
        out.update(mode=self.mode.value, created_at=self.created_at.isoformat())
        return out

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "ProviderToolSetting":
        created = raw.get("created_at")
        return cls(setting_id=str(raw["setting_id"]), tenant_id=str(raw.get("tenant_id") or ""),
                   mode=ProviderToolMode(raw["mode"]), project_id=str(raw.get("project_id") or ""),
                   agent_id=str(raw.get("agent_id") or ""), created_by=str(raw.get("created_by") or ""),
                   created_at=datetime.fromisoformat(created) if created else datetime.now(timezone.utc))


def mode_for(settings: Iterable[ProviderToolSetting], project_id: Optional[str],
             agent_id: Optional[str]) -> ProviderToolMode:
    """The most specific setting covering the scope, else denied."""
    covering = [s for s in settings if s.covers(project_id, agent_id)]
    return max(covering, key=lambda s: s.specificity).mode if covering else DEFAULT_MODE


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------

_COLUMNS = ("setting_id", "tenant_id", "mode", "project_id", "agent_id", "created_by", "created_at")


def _setting(values: Sequence[Any]) -> ProviderToolSetting:
    row = dict(zip(_COLUMNS, values))
    return ProviderToolSetting(setting_id=row["setting_id"], tenant_id=row["tenant_id"],
                               mode=ProviderToolMode(row["mode"]), project_id=row["project_id"] or "",
                               agent_id=row["agent_id"] or "", created_by=row["created_by"] or "",
                               created_at=row["created_at"])


class ProviderToolSettingRecord:
    """What the API and the projection need from ``catalog.provider_tool_settings``."""

    def list(self, tenant_id: str) -> List[ProviderToolSetting]: raise NotImplementedError
    def put(self, setting: ProviderToolSetting) -> ProviderToolSetting:
        """Store the setting (replacing one for the same scope) and move the revision; what is stored."""
        raise NotImplementedError
    def remove(self, tenant_id: str, setting_id: str) -> Optional[ProviderToolSetting]:
        """Delete the setting and move the revision; the setting, or None when there is no such setting."""
        raise NotImplementedError


class PostgresProviderToolSettingRecord(ProviderToolSettingRecord):
    """``catalog.provider_tool_settings`` through the catalog login; changes move the ``oversight`` revision."""

    def __init__(self, pool: Any = None) -> None:
        self._pool = pool

    @property
    def pool(self) -> Any:
        from motet.core.records.catalog import catalog_pool

        return self._pool or catalog_pool()

    def list(self, tenant_id: str) -> List[ProviderToolSetting]:
        def _fn(cur: Any) -> List[ProviderToolSetting]:
            cur.execute(f"SELECT {', '.join(_COLUMNS)} FROM catalog.provider_tool_settings WHERE tenant_id = %s "
                        "ORDER BY project_id, agent_id", (tenant_id,))
            return [_setting(values) for values in cur.fetchall()]

        result: List[ProviderToolSetting] = self.pool.run("provider_tool_settings_list", _fn)
        return result

    def put(self, setting: ProviderToolSetting) -> ProviderToolSetting:
        from motet.core.oversight.action_record import FAMILY
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> ProviderToolSetting:
            with cur.connection.transaction():
                cur.execute(
                    f"INSERT INTO catalog.provider_tool_settings ({', '.join(_COLUMNS)}) "
                    f"VALUES ({', '.join(['%s'] * len(_COLUMNS))}) ON CONFLICT (tenant_id, project_id, agent_id) "
                    "DO UPDATE SET mode = EXCLUDED.mode, created_by = EXCLUDED.created_by, "
                    f"created_at = EXCLUDED.created_at RETURNING {', '.join(_COLUMNS)}",
                    (setting.setting_id, setting.tenant_id, setting.mode.value, setting.project_id, setting.agent_id,
                     setting.created_by, setting.created_at))
                stored = _setting(cur.fetchone())
                bump_revision(cur, FAMILY, setting.tenant_id)
                return stored

        result: ProviderToolSetting = self.pool.run("provider_tool_settings_put", _fn)
        return result

    def remove(self, tenant_id: str, setting_id: str) -> Optional[ProviderToolSetting]:
        from motet.core.oversight.action_record import FAMILY
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> Optional[ProviderToolSetting]:
            with cur.connection.transaction():
                cur.execute(f"DELETE FROM catalog.provider_tool_settings WHERE tenant_id = %s AND setting_id = %s "
                            f"RETURNING {', '.join(_COLUMNS)}", (tenant_id, setting_id))
                found = cur.fetchone()
                if not found:
                    return None
                bump_revision(cur, FAMILY, tenant_id)
                return _setting(found)

        result: Optional[ProviderToolSetting] = self.pool.run("provider_tool_settings_remove", _fn)
        return result


record_slot: RecordSlot[ProviderToolSettingRecord] = RecordSlot(PostgresProviderToolSettingRecord)
get_provider_tool_setting_record = record_slot.get


def _audit(command_type: str, setting: ProviderToolSetting, actor: str) -> None:
    """One Audit row for a setting change, written strictly first (raises when it cannot be)."""
    from motet.core.audit.events import record_api_action

    where = f"project {setting.project_id}" if setting.project_id else "every project"
    agent = f", agent {setting.agent_id}" if setting.agent_id else ""
    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": command_type, "task_id": f"provider_tools:{setting.tenant_id}",
        "tenant_id": setting.tenant_id, "principal_id": actor, "project_id": setting.project_id or None,
        "detail": f"provider tools {setting.mode.value} in {where}{agent}",
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }, strict=True)


def put_setting(tenant_id: str, *, mode: ProviderToolMode, actor: str, project_id: str = "", agent_id: str = "",
                redis: Any = None) -> ProviderToolSetting:
    """Set the mode for a scope (Audit row first) and project the tenant's oversight policy."""
    from motet.core.oversight.action_record import get_action_scope_record, project_after_change

    setting = ProviderToolSetting(setting_id=str(uuid.uuid4()), tenant_id=tenant_id, mode=ProviderToolMode(mode),
                                  project_id=(project_id or "").strip(), agent_id=(agent_id or "").strip(),
                                  created_by=actor)
    _audit(AUDIT_SETTING_SET, setting, actor)
    stored = get_provider_tool_setting_record().put(setting)
    logger.info("provider_tools_setting_set", tenant_id=tenant_id, mode=setting.mode.value,
                project_id=setting.project_id, agent_id=setting.agent_id)
    project_after_change(tenant_id, get_action_scope_record(), redis)
    return stored


def remove_setting(tenant_id: str, setting_id: str, *, actor: str,
                   redis: Any = None) -> Optional[ProviderToolSetting]:
    """Remove a setting (Audit row first): the scope falls back to a wider one, or denied."""
    from motet.core.oversight.action_record import get_action_scope_record, project_after_change

    record = get_provider_tool_setting_record()
    setting = next((s for s in record.list(tenant_id) if s.setting_id == setting_id), None)
    if setting is None:
        return None
    _audit(AUDIT_SETTING_REMOVED, setting, actor)
    removed = record.remove(tenant_id, setting_id)
    logger.info("provider_tools_setting_removed", tenant_id=tenant_id)
    project_after_change(tenant_id, get_action_scope_record(), redis)
    return removed


# ---------------------------------------------------------------------------
# Before the request: which provider tools may be attached
# ---------------------------------------------------------------------------


def allowed_provider_tools(tenant_id: str, project_id: Optional[str], agent_id: Optional[str],
                           names: Sequence[str]) -> List[str]:
    """Those of ``names`` a request made for the tenant may carry: none unless allowed, then those rules allow."""
    from motet.core.oversight.action_record import projected_policy
    from motet.core.oversight.tool_policy import Effect, effect_for, tenant_rules

    if not names:
        return []
    policy = projected_policy(tenant_id)
    if policy is None or mode_for(policy.provider_tools, project_id, agent_id) is not ProviderToolMode.ALLOWED:
        return []
    try:
        rules = tenant_rules(tenant_id)
    except Exception as exc:  # an unreadable tool policy never attaches a tool it might deny
        logger.warning("provider_tools_policy_unreadable", tenant_id=tenant_id, error=str(exc),
                       error_type=type(exc).__name__)
        return []
    return [n for n in names if effect_for(rules, n, project_id=project_id, agent_id=agent_id) is Effect.ALLOW]


# ---------------------------------------------------------------------------
# After the response: what the provider ran
# ---------------------------------------------------------------------------


def provider_calls_from(tool_calls: Iterable[Mapping[str, Any]],
                        tool_uses: Iterable[Mapping[str, Any]] = ()) -> List[Dict[str, Any]]:
    """The provider-run calls in a response: tool calls marked ``kind: provider`` and provider tool-use events.

    One per call id (an adapter may report a call both ways).
    """
    out: List[Dict[str, Any]] = []
    seen = set()
    for tc in tool_calls:
        if tc.get("kind") != "provider":
            continue
        args = tc.get("arguments")
        if not isinstance(args, dict):
            try:
                args = json.loads(tc.get("arguments_json") or "{}")
            except (TypeError, ValueError):
                args = {"arguments_json": tc.get("arguments_json")}
        out.append({"call_id": str(tc.get("call_id") or ""), "tool_name": str(tc.get("tool_name") or ""),
                    "arguments": args if isinstance(args, dict) else {}})
        seen.add(str(tc.get("call_id") or ""))
    for use in tool_uses:
        call_id = str(use.get("call_id") or (use.get("arguments") or {}).get("id") or "")
        if call_id and call_id in seen:
            continue
        out.append({"call_id": call_id, "tool_name": str(use.get("tool_name") or ""),
                    "arguments": dict(use.get("arguments") or {})})
        seen.add(call_id)
    return [c for c in out if c["tool_name"]]


def _provider_target(tool_name: str) -> str:
    return tool_name.split(".", 1)[0] if "." in tool_name else "provider"


def observe_provider_tools(motet: Any, calls: Sequence[Mapping[str, Any]],
                           citations: Optional[Sequence[Mapping[str, Any]]] = None) -> None:
    """Record what the provider ran: an action record entry each (where the record is on), arguments checked, flag only.

    Never raises: the response has already been produced.
    """
    from motet.core.oversight.checks import check_tool_call

    tenant_id = str(getattr(motet, "tenant_id", "") or "")
    if not calls or not tenant_id or getattr(motet, "replaying", False):
        return
    for call in calls:
        name = str(call.get("tool_name") or "")
        arguments = dict(call.get("arguments") or {})
        try:
            check_tool_call(motet, name, arguments, can_block=False)
            _record_call(motet, name, arguments, call_id=str(call.get("call_id") or ""), citations=citations)
        except Exception as exc:
            logger.warning("provider_tool_not_observed", tenant_id=tenant_id, tool_name=name, error=str(exc),
                           error_type=type(exc).__name__)
    logger.info("provider_tools_observed", tenant_id=tenant_id, calls=[c.get("tool_name") for c in calls])


def _record_call(motet: Any, name: str, arguments: Dict[str, Any], *, call_id: str,
                 citations: Optional[Sequence[Mapping[str, Any]]]) -> None:
    from motet.core.activity.record import record_action
    from motet.core.oversight.action_record import actions_scope
    from motet.core.oversight.oversight_agent import oversight_agent_id

    agent_id = oversight_agent_id(motet) or ""
    scope = actions_scope(getattr(motet, "tenant_id", None), getattr(motet, "project_id", None), agent_id)
    if scope is None:
        return
    envelope = {
        "tenant_id": getattr(motet, "tenant_id", ""), "project_id": getattr(motet, "project_id", ""),
        "principal_id": getattr(motet, "principal_id", ""), "conversation_id": getattr(motet, "conversation_id", ""),
        "task_id": getattr(motet, "task_id", ""), "command_id": getattr(motet, "command_id", ""),
        "parent_command_id": "", "command_type": PROVIDER_TOOL_COMMAND_TYPE,
    }
    command = SimpleNamespace(data={"tool_name": name, "parameters": arguments, "tool_call_id": call_id})
    outcome = {"status": "completed", "result": {"data": {"citations": list(citations or [])}}}
    record_action(envelope, command, outcome, retention_days=scope.retention_days, keep_content=scope.keep_content,
                  status="completed", tool_name=name, agent_id=agent_id)


def provider_tools_notice(tenant_id: str, project_id: str) -> Optional[str]:
    """The sentence a member reads when agents in their project may use the provider's own tools (reads the record)."""
    settings = get_provider_tool_setting_record().list(tenant_id)
    agents = {None, *(s.agent_id for s in settings if s.agent_id)}
    if not any(mode_for(settings, project_id, a) is ProviderToolMode.ALLOWED for a in agents):
        return None
    return ("Some agents here use the model provider's own tools, such as its web search; those calls are recorded "
            "and checked after they run, and cannot wait for approval or be blocked.")


__all__ = [
    "AUDIT_SETTING_REMOVED", "AUDIT_SETTING_SET", "DEFAULT_MODE", "PROVIDER_TOOL_COMMAND_TYPE",
    "PostgresProviderToolSettingRecord", "ProviderToolMode", "ProviderToolSetting", "ProviderToolSettingRecord",
    "allowed_provider_tools", "get_provider_tool_setting_record", "mode_for", "observe_provider_tools",
    "provider_calls_from", "provider_tools_notice", "put_setting", "record_slot", "remove_setting",
]
