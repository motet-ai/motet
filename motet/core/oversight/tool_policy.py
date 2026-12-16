"""
Motet - Tool policy: which tools an organization's agents may call

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    An organization's rules for its agents' tools (``catalog.tool_rules``).
    A rule names a tool (``mcp.github.create_issue``), a group of tools
    (``mcp.github.*``, ``my_bundle.*``) or every tool (``*``); a project or
    every project; an agent or every agent; and its effect:

    - ``allow``: the agent calls it;
    - ``approve``: a call waits for an approver (``motet.core.oversight.approvals``);
    - ``deny``: the agent is never offered it, and a call is refused.

    The strictest matching rule wins (``deny`` over ``approve`` over
    ``allow``); a tool no rule matches is allowed. The platform's own tool
    policy (the agent's tool filter, the operator's lists) stays the outer
    bound: a rule only narrows what the agent may do.

    One tool asks first with no rule: a tool of an MCP server the
    organization trusts to change its tools, which the server's review
    never read (``mcp.tool_review.unreviewed_tool``). A call to it is
    ``approve`` unless a rule that names the tool or its server
    (``mcp.github.new_tool``, ``mcp.github.*``) says otherwise; a wider
    rule (``mcp.*``, ``*``) can make it stricter and never looser.
    ``effect_for_call`` is the effect a call is held to and the one
    place that step lives; ``effect_for`` reads the rules alone. When the
    server's review cannot be read the tool asks first.

    A tool may ask the person before each call (``asks_person`` at
    registration, ``core.schedule_command``): a rule that names the tool
    itself and allows it (``allowed_by_name``) turns that ask off; a
    group or ``*`` rule does not.

    A rule on ``core.device_shell`` may also name a command pattern
    (``command``, a ``motet_sdk.shell_rules`` pattern such as ``git push
    *``). It then applies to the commands it matches, not to the tool, and
    may also ``ask`` (the person whose device it is decides); ``approve``
    there means the person and then the approvers.
    ``motet.core.devices.shell_policy`` holds a command to these rules with
    the person's and the device's own; ``effect_for`` never reads them.

    Tenant admins add and remove rules (``add_rule``, ``remove_rule``), each
    change an Audit row written first. Each change moves the tenant's
    ``tool_policy`` revision and projects its rules to
    ``{tenant}:policy:tools`` (read-only for seats), which ``tenant_rules``
    reads with a short cache; ``imf.catalog.project`` rebuilds a projection
    Valkey lost.

Dependencies:
    - motet.core.records.catalog: the catalog pool and revisions
    - motet.core.records.cache: revision-first projection and its reconcile
    - motet.core.audit.events: the Audit rows

Usage:
    from motet.core.oversight.tool_policy import Effect, add_rule, effect_for, tenant_rules

    add_rule("acme", tool="mcp.github.*", effect=Effect.APPROVE, project_id="default", actor="admin-1")
    add_rule("acme", tool="core.device_shell", command="git push *", effect=Effect.ASK, actor="admin-1")
    effect_for(tenant_rules("acme"), "mcp.github.create_issue", project_id="default", agent_id="core.default")
    effect_for_call(tenant_rules("acme"), "mcp.github.new_tool", tenant_id="acme", project_id="default",
                    agent_id="core.default")       # approve: no review read it and no rule names it

Notes:
    - The meta tools that dispatch or find other tools (``core.tool_call``,
      ``core.tools_search``, ``core.tools_list``) are never matched: the
      loop checks the target a ``core.tool_call`` names instead.
    - A seat reads the projection only; with none there are no rules.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import structlog

from motet.core.distributed.tenant_keys import normalize_tenant_id, product_key, tenant_key
from motet.core.records.slot import RecordSlot
from motet_sdk.link.device import device_tool_name
# One effect for the tool policy and the command rules (allow < ask < approve < deny); ask is a command pattern's only.
from motet_sdk.shell_rules import Effect, stricter

logger = structlog.get_logger(__name__)

FAMILY = "tool_policy"
SENTINEL_KEY = product_key("catalog:projected:tool_policy")
CACHE_SECONDS = 15.0
NOTE_MAX_CHARS = 300
#: The tools that dispatch or find other tools: never matched; a call through ``core.tool_call`` is checked on its target.
META_TOOLS = frozenset({"core.tool_call", "core.tools_search", "core.tools_list"})
_TOOL_PATTERN = re.compile(r"^(\*|[A-Za-z0-9_\-]+(\.[A-Za-z0-9_\-]+)*(\.\*)?)$")

#: What a search or a listing says in place of a tool the organization denies: the model tells the person.
BLOCKED_NOTE = ("Turned off by your organization's tool policy. Do not call it; tell the person their "
                "organization does not allow it, and that an admin can change that.")

#: The one tool whose rules may name a command pattern.
COMMAND_TOOL = device_tool_name("device_shell")

AUDIT_RULE_ADDED = "tool_policy.rule_added"
AUDIT_RULE_REMOVED = "tool_policy.rule_removed"




class ToolPolicyError(ValueError):
    """A rule that cannot be stored (invalid pattern, effect, or a meta tool)."""


@dataclass(frozen=True)
class ToolRule:
    """One rule: the tool or group it names, where it applies, and its effect."""

    rule_id: str
    tenant_id: str
    tool: str
    effect: Effect
    project_id: str = ""
    agent_id: str = ""
    note: str = ""
    created_by: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    #: A command pattern (``core.device_shell`` only): the rule applies to the commands it matches, not to the tool.
    command: str = ""

    def applies(self, tool_name: str, *, project_id: Optional[str], agent_id: Optional[str]) -> bool:
        """Whether the rule's tool, project and agent take in this call (its command pattern aside)."""
        if self.project_id and self.project_id != (project_id or ""):
            return False
        if self.agent_id and self.agent_id != (agent_id or ""):
            return False
        return tool_matches(self.tool, tool_name)

    def matches(self, tool_name: str, *, project_id: Optional[str], agent_id: Optional[str]) -> bool:
        """Whether the rule applies to ``tool_name`` itself: a rule with a command pattern never does."""
        return not self.command and self.applies(tool_name, project_id=project_id, agent_id=agent_id)

    def to_json(self) -> Dict[str, Any]:
        out = asdict(self)
        out["effect"] = self.effect.value
        out["created_at"] = self.created_at.isoformat()
        return out

    @classmethod
    def from_json(cls, raw: Dict[str, Any]) -> "ToolRule":
        created = raw.get("created_at")
        return cls(
            rule_id=str(raw["rule_id"]), tenant_id=str(raw.get("tenant_id") or ""), tool=str(raw["tool"]),
            effect=Effect(raw["effect"]), project_id=str(raw.get("project_id") or ""),
            agent_id=str(raw.get("agent_id") or ""), note=str(raw.get("note") or ""),
            created_by=str(raw.get("created_by") or ""),
            created_at=datetime.fromisoformat(created) if created else datetime.now(timezone.utc),
            command=str(raw.get("command") or ""))


def tool_matches(pattern: str, tool_name: str) -> bool:
    """``*`` matches every tool, ``a.b.*`` every tool under ``a.b.``, anything else that exact name."""
    name = (tool_name or "").strip()
    if not name or name in META_TOOLS:
        return False
    if pattern == "*":
        return True
    if pattern.endswith(".*"):
        return name.startswith(pattern[:-1])
    return name == pattern


def validate_pattern(pattern: str) -> str:
    """The pattern, stripped; ``ToolPolicyError`` when it is not a tool name, a ``prefix.*`` group or ``*``."""
    value = (pattern or "").strip()
    if not _TOOL_PATTERN.match(value):
        raise ToolPolicyError("A rule names a tool (mcp.github.create_issue), a group (mcp.github.*) or every tool (*)")
    if value in META_TOOLS:
        raise ToolPolicyError(f"{value} finds or dispatches other tools; a rule on it would apply to every tool")
    return value


def validate_command(tool: str, command: str, effect: Effect) -> str:
    """The command pattern, checked; ``ToolPolicyError`` when it is not one, names another tool, or ``ask`` has none."""
    from motet_sdk.shell_rules import validate_pattern as validate_command_pattern

    value = (command or "").strip()
    if not value:
        if effect is Effect.ASK:
            raise ToolPolicyError(f"ask applies to a command pattern on {COMMAND_TOOL}: name the command")
        return ""
    if tool != COMMAND_TOOL:
        raise ToolPolicyError(f"Only a rule on {COMMAND_TOOL} names a command pattern")
    try:
        return validate_command_pattern(value)
    except ValueError as exc:
        raise ToolPolicyError(str(exc)) from exc


def effect_for(rules: Iterable[ToolRule], tool_name: str, *, project_id: Optional[str],
               agent_id: Optional[str]) -> Effect:
    """The strictest effect of the rules on the tool itself that match; ``allow`` when none does."""
    effect = Effect.ALLOW
    for rule in rules:
        if rule.matches(tool_name, project_id=project_id, agent_id=agent_id):
            effect = stricter(effect, rule.effect)
    return effect


def allowed_by_name(rules: Iterable[ToolRule], tool_name: str, *, project_id: Optional[str],
                    agent_id: Optional[str]) -> bool:
    """Whether a rule naming ``tool_name`` itself allows it here and no stricter rule matches.

    A group or ``*`` rule never counts: it is what turns off a tool's own ask (``call_gate.asks_person``).
    """
    kept = list(rules)
    named = any(rule.tool == tool_name and rule.effect is Effect.ALLOW
                and rule.matches(tool_name, project_id=project_id, agent_id=agent_id) for rule in kept)
    return named and effect_for(kept, tool_name, project_id=project_id, agent_id=agent_id) is Effect.ALLOW


def _mcp_parts(tool_name: str) -> Optional[Tuple[str, str]]:
    """``(server id, tool)`` of an ``mcp.{server}.{tool}`` name, or None."""
    parts = (tool_name or "").strip().split(".", 2)
    return (parts[1], parts[2]) if len(parts) == 3 and parts[0] == "mcp" and parts[1] and parts[2] else None


def never_reviewed(tenant_id: Optional[str], tool_name: str) -> bool:
    """Whether ``tool_name`` is an MCP tool the organization's install can run and no review read.

    Read from the organization's installed servers (``bundles.mcp_installs``, cached there), so it holds for
    any caller of the name. True when the install or its review cannot be read: an unread review never lets a
    tool run freely.
    """
    parts = _mcp_parts(tool_name)
    tenant = normalize_tenant_id(tenant_id)
    if parts is None or not tenant:
        return False
    from motet.core.bundles.mcp_installs import installed_mcp_services
    from motet.core.mcp.tool_review import review_for_installed, unreviewed_tool

    try:
        entry = installed_mcp_services(tenant).get(parts[0])
        return entry is not None and unreviewed_tool(review_for_installed(entry), parts[1])
    except Exception as exc:
        logger.warning("tool_policy_review_unreadable", tenant_id=tenant, tool_name=tool_name, error=str(exc),
                       error_type=type(exc).__name__, exc_info=True, note="the tool asks first")
        return True


def effect_for_call(rules: Iterable[ToolRule], tool_name: str, *, tenant_id: Optional[str],
                    project_id: Optional[str], agent_id: Optional[str]) -> Effect:
    """The effect a call to ``tool_name`` is held to: the rules', and ``approve`` for a tool no review read.

    A tool of a trusted MCP server that its review never read (``never_reviewed``) asks first unless a rule
    naming the tool or its server (``mcp.{server}.*``) matches; then the rules decide as for any tool. A wider
    rule never loosens it, and ``deny`` wins as always.
    """
    kept = list(rules)
    effect = effect_for(kept, tool_name, project_id=project_id, agent_id=agent_id)
    parts = _mcp_parts(tool_name)
    if effect is Effect.DENY or parts is None or not never_reviewed(tenant_id, tool_name):
        return effect
    own = {tool_name.strip(), f"mcp.{parts[0]}.*"}
    if any(rule.tool in own and rule.matches(tool_name, project_id=project_id, agent_id=agent_id) for rule in kept):
        return effect
    return stricter(effect, Effect.APPROVE)


def denied_tools(rules: Iterable[ToolRule], tool_names: Iterable[str], *, project_id: Optional[str],
                 agent_id: Optional[str]) -> List[str]:
    """Those of ``tool_names`` the rules deny."""
    kept = list(rules)
    return [n for n in tool_names
            if effect_for(kept, n, project_id=project_id, agent_id=agent_id) is Effect.DENY]


def policy_agent_id(motet: Any) -> Optional[str]:
    """The agent the tool policy names for a command context: a sub-agent's call is held to its parent agent's rules."""
    command = getattr(motet, "_command", None)
    metadata = getattr(getattr(command, "distributed_context", None), "metadata", None) or {}
    if not isinstance(metadata, dict):
        return None
    # A sub-agent is held to its parent agent's rules.
    agent_id = metadata.get("parent_agent_id") or metadata.get("agent_id")
    return str(agent_id) if agent_id else None


def mark_blocked(items: List[Dict[str, Any]], motet: Any) -> List[Dict[str, Any]]:
    """``items`` (dicts with a ``name``) with each tool the tenant denies cut to its name and ``BLOCKED_NOTE``.

    A denied tool stays visible as blocked rather than missing, so the
    agent says the organization turned it off instead of that it does not
    exist; its description and schema are left out, so nothing invites a call.
    An agent skill (``type: skill``, from ``core.tools_search``) is not a
    tool and is never marked.
    """
    rules = tenant_rules(getattr(motet, "tenant_id", None)) if motet is not None else []
    if not rules:
        return items

    def is_tool(item: Any) -> bool:
        return isinstance(item, dict) and item.get("type") != "skill"

    names = [str(i.get("name") or "") for i in items if is_tool(i)]
    denied = set(denied_tools(rules, names, project_id=getattr(motet, "project_id", None),
                              agent_id=policy_agent_id(motet)))
    if not denied:
        return items
    return [{"name": item["name"], "blocked": True, "note": BLOCKED_NOTE}
            if is_tool(item) and str(item.get("name") or "") in denied else item for item in items]


@dataclass(frozen=True)
class OversightNotice:
    """The oversight that applies to a member in one project, in words."""

    approval_tools: Tuple[str, ...] = ()
    denied_tools: Tuple[str, ...] = ()
    approvers: str = ""
    approval_text: Optional[str] = None
    denied_text: Optional[str] = None
    #: Whether the organization keeps the action record here, and for how long.
    record_text: Optional[str] = None
    #: Whether reviewers read the action record here.
    review_text: Optional[str] = None
    #: Which machine checks read the agents' calls, results and replies here.
    checks_text: Optional[str] = None
    #: Whether agents here use the model provider's own tools (checked only after they run).
    provider_tools_text: Optional[str] = None

    @property
    def text(self) -> Optional[str]:
        """Every sentence, for a notice line; None when no oversight applies."""
        return " ".join(sentence for _key, _label, sentence in self.tags) or None

    @property
    def tags(self) -> List[Tuple[str, str, str]]:
        """(key, short label, sentence) for each part that applies, in the notice's order: a tag a panel shows
        with its sentence on hover."""
        parts = (("tools_off", "Some tools off", self.denied_text),
                 ("approval", "Some tools need approval", self.approval_text),
                 ("record", "Actions recorded", self.record_text),
                 ("review", "Actions reviewed", self.review_text),
                 ("checks", "Checks on", self.checks_text),
                 ("provider_tools", "Provider tools on", self.provider_tools_text))
        return [(key, label, sentence) for key, label, sentence in parts if sentence]


#: What a member of a project with reviewers is told.
REVIEW_TEXT = "Agent actions in this project are reviewed by your organization."


def _record_sentences(tenant_id: str, project_id: str) -> Tuple[Optional[str], Optional[str]]:
    """The action record's and the reviewers' sentences for a project (reads the record and the grants)."""
    from motet.core.oversight.action_record import scopes_for_project
    from motet.core.privacy.grants import GrantKind, get_grant_record
    from motet.core.tenancy.admin_data_access import AdminDataAccess
    from motet.core.tenancy.tenant_registry import TenantRegistry

    scopes = scopes_for_project(tenant_id, project_id)
    off = TenantRegistry().get_tenant(tenant_id).admin_data_access is AdminDataAccess.OFF
    record_text = None
    if scopes:
        whole = [s.retention_days for s in scopes if not s.agent_id]
        what = "what the agents do here (the tools they call, not what was said)" if off else \
            "what the agents do here: the tools they call with their inputs and results, and each message and reply"
        record_text = (f"Your organization keeps a record of {what}, for {max(whole)} days." if whole else
                       f"Your organization keeps a record of what some agents do here{' (not what was said)' if off else ''}.")
    review_text = None
    if not off:
        now = datetime.now(timezone.utc)
        reviewers = [g for g in get_grant_record().list_kind(tenant_id, GrantKind.REVIEWER, ended_since=now)
                     if g.active(now) and (g.project_id is None or g.project_id == project_id)]
        review_text = REVIEW_TEXT if reviewers and scopes else None
    return record_text, review_text


def oversight_notice(tenant_id: str, project_id: str) -> OversightNotice:
    """The member's notice: tools needing approval and who approves, tools turned off, the record, reviewers, checks."""
    from motet.core.oversight.approvals import Approval, approver_ids
    from motet.core.oversight.checks import checks_notice
    from motet.core.oversight.provider_tools import provider_tools_notice

    rules = [r for r in get_tool_rule_record().list(tenant_id) if not r.project_id or r.project_id == project_id]

    def named(effect: Effect) -> Tuple[str, ...]:
        return tuple(sorted({r.tool + (f" ({r.agent_id})" if r.agent_id else "") for r in rules
                             if r.effect is effect and not r.command}))

    approve, deny = named(Effect.APPROVE), named(Effect.DENY)
    now = datetime.now(timezone.utc)
    holders = approver_ids(Approval(approval_id="", tenant_id=tenant_id, principal_id="", checkpoint_id="",
                                    created_at=now, expires_at=now, project_id=project_id))
    who = "your organization's admins" if holders is None else (
        "1 approver in your organization" if len(holders) == 1 else f"{len(holders)} approvers in your organization")
    record_text, review_text = _record_sentences(tenant_id, project_id)
    return OversightNotice(
        approval_tools=approve, denied_tools=deny, approvers=who,
        approval_text=(f"Some tools need approval before the agent uses them here; {who} see the details of those calls."
                       if approve else None),
        denied_text="Your organization has turned some tools off in this project." if deny else None,
        record_text=record_text, review_text=review_text, checks_text=checks_notice(tenant_id, project_id),
        provider_tools_text=provider_tools_notice(tenant_id, project_id))


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------

_COLUMNS = ("rule_id", "tenant_id", "tool", "effect", "project_id", "agent_id", "note", "created_by", "created_at",
            "command")


def _rule(values: Sequence[Any]) -> ToolRule:
    row = dict(zip(_COLUMNS, values))
    return ToolRule(rule_id=row["rule_id"], tenant_id=row["tenant_id"], tool=row["tool"], effect=Effect(row["effect"]),
                    project_id=row["project_id"] or "", agent_id=row["agent_id"] or "", note=row["note"] or "",
                    created_by=row["created_by"] or "", created_at=row["created_at"], command=row["command"] or "")


class ToolRuleRecord:
    """What the tool policy API and the projection need from ``catalog.tool_rules``."""

    def list(self, tenant_id: str) -> List[ToolRule]: raise NotImplementedError
    def add(self, rule: ToolRule) -> bool:
        """Store the rule and move the revision; False when one with the same tool, command and scope exists."""
        raise NotImplementedError
    def remove(self, tenant_id: str, rule_id: str) -> Optional[ToolRule]:
        """Delete the rule and move the revision; the rule, or None when there is no such rule."""
        raise NotImplementedError
    def revision(self, tenant_id: str) -> int: raise NotImplementedError
    def revisions(self) -> List[Tuple[str, int]]: raise NotImplementedError


class PostgresToolRuleRecord(ToolRuleRecord):
    """``catalog.tool_rules`` through the catalog login."""

    def __init__(self, pool: Any = None) -> None:
        self._pool = pool

    @property
    def pool(self) -> Any:
        from motet.core.records.catalog import catalog_pool

        return self._pool or catalog_pool()

    def list(self, tenant_id: str) -> List[ToolRule]:
        def _fn(cur: Any) -> List[ToolRule]:
            cur.execute(f"SELECT {', '.join(_COLUMNS)} FROM catalog.tool_rules WHERE tenant_id = %s "
                        "ORDER BY tool, command, project_id, agent_id", (tenant_id,))
            return [_rule(values) for values in cur.fetchall()]

        result: List[ToolRule] = self.pool.run("tool_rules_list", _fn)
        return result

    def add(self, rule: ToolRule) -> bool:
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> bool:
            with cur.connection.transaction():
                cur.execute(
                    f"INSERT INTO catalog.tool_rules ({', '.join(_COLUMNS)}) VALUES ({', '.join(['%s'] * len(_COLUMNS))}) "
                    "ON CONFLICT (tenant_id, tool, command, project_id, agent_id) DO NOTHING",
                    (rule.rule_id, rule.tenant_id, rule.tool, rule.effect.value, rule.project_id, rule.agent_id,
                     rule.note, rule.created_by, rule.created_at, rule.command))
                if cur.rowcount != 1:
                    return False
                bump_revision(cur, FAMILY, rule.tenant_id)
                return True

        return bool(self.pool.run("tool_rules_add", _fn))

    def remove(self, tenant_id: str, rule_id: str) -> Optional[ToolRule]:
        from motet.core.records.catalog import bump_revision

        def _fn(cur: Any) -> Optional[ToolRule]:
            with cur.connection.transaction():
                cur.execute(f"DELETE FROM catalog.tool_rules WHERE tenant_id = %s AND rule_id = %s "
                            f"RETURNING {', '.join(_COLUMNS)}", (tenant_id, rule_id))
                found = cur.fetchone()
                if not found:
                    return None
                bump_revision(cur, FAMILY, tenant_id)
                return _rule(found)

        result: Optional[ToolRule] = self.pool.run("tool_rules_remove", _fn)
        return result

    def revision(self, tenant_id: str) -> int:
        def _fn(cur: Any) -> int:
            cur.execute("SELECT rev FROM catalog.revisions WHERE family = %s AND owner = %s", (FAMILY, tenant_id))
            found = cur.fetchone()
            return int(found[0]) if found else 0

        result: int = self.pool.run("tool_rules_revision", _fn)
        return result

    def revisions(self) -> List[Tuple[str, int]]:
        from motet.core.records.catalog import family_revisions

        return family_revisions(self.pool, FAMILY)


record_slot: RecordSlot[ToolRuleRecord] = RecordSlot(PostgresToolRuleRecord)
get_tool_rule_record = record_slot.get


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------


def policy_key(tenant_id: str) -> str:
    """``{tenant}:policy:tools``: read-only for seats."""
    return tenant_key(tenant_id, "policy:tools")


def revision_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, "policy:tools:rev")


def project_tool_policy(redis: Any, record: ToolRuleRecord, tenant_id: str) -> bool:
    """Project a tenant's rules at its revision; True when Valkey took it. Never raises."""
    from motet.core.records.cache import ProjectionOp, project

    try:
        revision = record.revision(tenant_id)
        if revision <= 0:
            return False
        rules = [r.to_json() for r in record.list(tenant_id)]
        return project(redis, revision_key(tenant_id), revision,
                       [ProjectionOp.hash(policy_key(tenant_id), {"rules": json.dumps(rules, separators=(",", ":"))})])
    except Exception as exc:
        logger.error("tool_policy_projection_failed", tenant_id=tenant_id, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return False


def reconcile_tool_policy_projection(redis: Any, record: ToolRuleRecord, *, force: bool = False) -> Dict[str, Any]:
    """Project every tenant's rules that Valkey lost or holds behind the record."""
    from motet.core.records.cache import reconcile_projection

    return reconcile_projection(
        redis, label=FAMILY, sentinel_key=SENTINEL_KEY, revisions=record.revisions, revision_key=revision_key,
        rebuild=lambda tenant_id: project_tool_policy(redis, record, tenant_id), force=force,
    )


_cache: Dict[str, Tuple[float, List[ToolRule]]] = {}


def _redis() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client, get_sync_redis_client

    return get_portal_redis_client("tool_policy", sync_client=get_sync_redis_client("tool_policy"))


def tenant_rules(tenant_id: Optional[str], *, fresh: bool = False) -> List[ToolRule]:
    """The tenant's rules from the projection (cached ``CACHE_SECONDS``); none when it has none.

    A failed read raises: an outage is never read as "no rules", which would
    let a denied tool run.
    """
    from motet.core.utils.redis_decode import redis_text

    tenant = normalize_tenant_id(tenant_id)
    if not tenant:
        return []
    now = time.monotonic()
    cached = _cache.get(tenant)
    if cached and not fresh and now - cached[0] < CACHE_SECONDS:
        return cached[1]
    raw = _redis().hget(policy_key(tenant), "rules")
    rules = [ToolRule.from_json(r) for r in json.loads(redis_text(raw))] if raw is not None else []
    _cache[tenant] = (now, rules)
    return rules


def forget_cache() -> None:
    """Drop the cached rules (tests, and the API after a change it made)."""
    _cache.clear()


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------


def _audit(command_type: str, rule: ToolRule, actor: str) -> None:
    """One Audit row for a rule change, written strictly first (raises when it cannot be)."""
    from motet.core.audit.events import record_api_action

    scope = f"project {rule.project_id}" if rule.project_id else "every project"
    agent = f", agent {rule.agent_id}" if rule.agent_id else ""
    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": command_type, "task_id": f"tool_policy:{rule.tenant_id}",
        "tenant_id": rule.tenant_id, "principal_id": actor, "project_id": rule.project_id or None,
        "detail": f"{rule.effect.value} {rule.tool}{f' command {rule.command!r}' if rule.command else ''} in {scope}{agent}",
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }, strict=True)


def _project_after_change(tenant_id: str, record: ToolRuleRecord, redis: Any = None) -> None:
    try:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        target = redis or get_sync_redis_client("tool_policy")
        if not project_tool_policy(target, record, tenant_id):
            target.delete(policy_key(tenant_id))
    except Exception as exc:
        # The platform's reconcile projects it within its pass.
        logger.error("tool_policy_project_failed", tenant_id=tenant_id, error=str(exc), exc_info=True)
    forget_cache()


def add_rule(tenant_id: str, *, tool: str, effect: Effect, actor: str, project_id: str = "", agent_id: str = "",
             note: str = "", command: str = "", redis: Any = None) -> ToolRule:
    """Store a rule (Audit row first) and project the tenant's rules; ``ToolPolicyError`` when invalid or a duplicate."""
    record = get_tool_rule_record()
    name, chosen = validate_pattern(tool), Effect(effect)
    rule = ToolRule(rule_id=str(uuid.uuid4()), tenant_id=tenant_id, tool=name, effect=chosen,
                    project_id=(project_id or "").strip(), agent_id=(agent_id or "").strip(),
                    note=(note or "").strip()[:NOTE_MAX_CHARS], created_by=actor,
                    command=validate_command(name, command, chosen))
    duplicate = "A rule for that tool, command, project and agent exists; remove it first"
    if any((r.tool, r.command, r.project_id, r.agent_id) == (rule.tool, rule.command, rule.project_id, rule.agent_id)
           for r in record.list(tenant_id)):
        raise ToolPolicyError(duplicate)
    _audit(AUDIT_RULE_ADDED, rule, actor)
    if not record.add(rule):
        raise ToolPolicyError(duplicate)
    logger.info("tool_policy_rule_added", tenant_id=tenant_id, tool=rule.tool, effect=rule.effect.value,
                project_id=rule.project_id, agent_id=rule.agent_id, command=bool(rule.command))
    _project_after_change(tenant_id, record, redis)
    return rule


def remove_rule(tenant_id: str, rule_id: str, *, actor: str, redis: Any = None) -> Optional[ToolRule]:
    """Delete a rule (Audit row first) and project the tenant's rules; None when there is no such rule."""
    record = get_tool_rule_record()
    rule = next((r for r in record.list(tenant_id) if r.rule_id == rule_id), None)
    if rule is None:
        return None
    _audit(AUDIT_RULE_REMOVED, rule, actor)
    removed = record.remove(tenant_id, rule_id)
    logger.info("tool_policy_rule_removed", tenant_id=tenant_id, tool=rule.tool, effect=rule.effect.value)
    _project_after_change(tenant_id, record, redis)
    return removed


__all__ = [
    "AUDIT_RULE_ADDED", "AUDIT_RULE_REMOVED", "BLOCKED_NOTE", "COMMAND_TOOL", "Effect", "FAMILY", "META_TOOLS", "PostgresToolRuleRecord", "ToolPolicyError",
    "ToolRule", "ToolRuleRecord", "add_rule", "allowed_by_name", "denied_tools", "effect_for", "effect_for_call", "forget_cache",
    "get_tool_rule_record", "never_reviewed",
    "OversightNotice", "REVIEW_TEXT", "mark_blocked", "oversight_notice",
    "policy_key", "project_tool_policy", "reconcile_tool_policy_projection", "record_slot", "remove_rule",
    "policy_agent_id", "revision_key", "tenant_rules", "tool_matches", "validate_command", "validate_pattern",
]
