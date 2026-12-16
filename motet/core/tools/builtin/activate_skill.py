"""
Motet - Agent skill activation tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-06

Description:
    Exposes progressive-disclosure Agent Skills activation to the model. The
    catalog tells the model which skills the turn may use; this tool loads one
    full SKILL.md body plus a bounded resource listing when a matching task
    requires it.

Dependencies:
    - pydantic for the LLM-visible tool schema
    - structlog for the activation failure log
    - motet.core.skills.turn_skills for the turn's skill list and refusals
    - motet.core.skills.assembly for the activation payload
    - motet.core.bundles.exec_approval for the skill's network policy
    - motet.core.execution.workspace_entries for whether each of the skill's person accounts is ready
    - motet.core.tools.tool_output for the activation card's network line
    - motet.core.tools.protocol for consistent tool responses

Usage:
    The model calls core.activate_skill with {"name": "pdf"} after seeing the
    skill catalog. The loop offers ``name`` as an enum of the turn's skills.

Notes:
    - Only skills in the turn's list activate. The list's ids ride the
      command metadata from the turn; the tool rebuilds the list for its own
      tenant and project and refuses any other name with the cause (not in
      the agent's catalog, not installed for this tenant or project, or not
      installed at all).
    - A skill already active in the conversation (command metadata
      ``active_skill_ids``) answers ``status: already_active`` and is not
      loaded again. The loop adds each skill this tool loads to that list,
      and later turns load it as a protected system message.
    - The result carries ``content_kind: agent_skill``; the instructions reach
      the model whole unless they pass the loop's observation clip.
    - The tool does not eagerly read bundled resources referenced by the skill.
      It lists them so the model can load specific files as needed.
    - The answer's ``network`` says what the skill's scripts may reach (its
      bundle install's policy, ``exec_approval.skill_network``: ``text`` is
      "no network", "only <hosts>" or "the internet"), and the activation's
      card in chat shows it as its output line ("Network: ..."). Its
      ``credentials`` are the skill's credentialed upstreams
      (``exec_approval.skill_credentials``), one output line each
      ("Uses api.deepl.com with the secret deepl (in Authorization)"): the
      proxy adds the secret, and the skill's scripts never see it.
    - The answer's ``workspace_note`` (``workspace_note``) is the same for
      every skill but for its network: whether the workspace can download
      anything, that the skill's tools and packages are preinstalled (look
      with ``pip list`` / ``npm ls -g`` before installing), and to read the
      files ``SKILL.md`` refers to before running commands, since a library
      is imported from a script, not run as a command. A skill written for a
      laptop says to install what it uses; its workspace already has it.
    - A credential that names each person's Lockbox entry carries its
      ``state`` for the person the turn runs as
      (``workspace_entries.skill_entry_states``: ``ready``, the Lockbox's
      own state, or ``unknown`` when it could not be asked; no value is
      read). A credential in ``needs_scopes`` also carries the scopes it
      lacks (``missing_scopes``) and the ones of those the service's
      sign-in does not offer (``scopes_not_offered``). When one is not
      ready the answer carries ``accounts_note``
      (``skill_account_note``), which tells the agent to ask with
      ``core.lockbox_ask`` and ``for_skill`` when the person's request
      needs the account. The skill is activated either way.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Sequence

import structlog
from pydantic import BaseModel, Field

from motet.core.bundles.exec_approval import network_view, skill_credentials, skill_network
from motet.core.commands.context import get_motet_context_optional
from motet.core.skills.assembly import activate_skill_record
from motet.core.skills.turn_skills import SkillRefused, stamped_active_skill_ids, turn_skills_for
from motet.core.tools.protocol import err, ok
from motet.core.tools.tool_output import tool_output_sink

from ..registry import ToolRegistry

logger = structlog.get_logger(__name__)


class Params(BaseModel):
    name: str = Field(
        ...,
        description="Name of a skill in your catalog, e.g. 'pdf'.",
    )


def _fmt(result: Dict[str, Any]) -> str:
    payload = result.get("result") or {}
    if isinstance(payload, dict):
        sid = payload.get("skill_id") or payload.get("name") or "unknown"
        if payload.get("status") == "already_active":
            return f"skill_already_active(skill_id={sid})"
        return f"activated_skill(skill_id={sid})"
    return "activated_skill"


def skill_account_note(skill_id: str, waiting: Dict[str, str],
                       scopes: Optional[Mapping[str, Sequence[str]]] = None, *, tenant_id: Optional[str] = None,
                       narrowed: Optional[Mapping[str, str]] = None) -> str:
    """What the agent is told when a skill acts as the user at a service and the account is not ready.

    ``waiting`` is ``{service: state}`` for the credentials that are not
    ready, and ``scopes`` the scopes a ``needs_scopes`` service lacks. The
    agent asks with the connect tool when the user's request needs the
    account; it never asks for a token. ``narrowed`` is ``{service:
    reason}`` for the ones the organization does not allow skills to use
    (``lockbox_services.NARROWING_REASONS``): nothing the user does changes
    those, so the agent is told to say so and not to ask.
    """
    from motet.core.security.lockbox_services import narrowing_words

    from motet.core.security.lockbox_services import scopes_on_offer
    from motet.core.tools.name_hints import model_tool_name

    lacking = scopes or {}

    def said(service: str, state: str) -> str:
        named = lacking.get(service)
        return f"{service} (needs scopes: {', '.join(named)})" if named else f"{service} ({state.replace('_', ' ')})"

    what = "; ".join(said(service, state) for service, state in sorted(waiting.items()))
    absent = sorted({scope for service, named in lacking.items() for scope in scopes_on_offer(service, named, tenant_id)[1]})
    cannot = (f" The service's sign-in does not offer {', '.join(absent)}, so reconnecting cannot add that; the "
              "prompt tells the user." if absent else "")
    refused = dict(narrowed or {})
    if refused and set(refused) == set(waiting):
        said_no = "; ".join(f"{narrowing_words(reason, service)}" for service, reason in sorted(refused.items()))
        return (f"This skill acts as the user at a service it cannot use as them now: {said_no}. Its commands that "
                "reach it are refused. Tell the user; do not ask them to connect it or for a token.")
    if set(waiting.values()) == {"not_a_person"}:
        return (f"This skill acts as the user at {what}, with the user's own account, and this run is no "
                "person's, so its commands that reach it are refused. Say so; do not ask for a token.")
    return (
        f"This skill acts as the user at a service with the user's own account, which is not ready: {what}. Its "
        "commands that reach that service are refused until it is. If what the user asked for needs it, call "
        f"{model_tool_name('core.lockbox_ask')} with service_id set to that service and for_skill set to "
        f"\"{skill_id}\" before you run them; where that tool is not in your tool list, call "
        f"{model_tool_name('core.tool_call')} with tool_name \"core.lockbox_ask\" and those parameters. The user is "
        f"asked in the chat, and the skill's scripts never hold the token. Do not ask the user for a token.{cannot}"
    )


def workspace_note(network: Mapping[str, Any]) -> str:
    """What the agent is told about the workspace a skill's scripts run in, for any skill.

    A skill written for a laptop tells the reader to install what it uses; a skill's workspace already has its
    stack's tools and its bundle's packages, and usually no internet. From the skill's network (``network_view``)
    alone: whether an install can reach anything, to look before installing, and to read what ``SKILL.md`` refers
    to before running commands, since that says how its tools are used (a library is imported from a script, not
    run as a command)."""
    mode = str(network.get("mode") or "")
    hosts = [str(h) for h in network.get("hosts") or [] if str(h).strip()]
    if mode == "open":
        reach = "This skill's scripts run in a workspace that can reach the internet"
    elif hosts:
        reach = f"This skill's scripts run in a workspace that can reach only {', '.join(hosts)}"
    else:
        reach = "This skill's scripts run in a workspace with no internet access, so nothing can be downloaded"
    return (f"{reach}. What the skill needs is preinstalled with its image: check what is there (pip list, "
            "npm ls -g --depth=0, which <command>) before installing anything, and do not install a package that "
            "is already listed. Read the files this skill's SKILL.md refers to before running commands: they say "
            "how its tools are used, and a library such as a Node or Python package is imported from a script "
            "you write, not run as a command.")


def _accounts(tenant_id: Any, rec: Any, credentials: Any, network: Dict[str, Any]) -> Dict[str, Any]:
    """Mark each of the skill's credentials that names a person's entry with its ``state`` (in ``network``), and
    answer ``{"accounts_note": ...}`` when one is not ready; ``{}`` otherwise."""
    from motet.core.execution.workspace_entries import STATE_READY, STATE_UNKNOWN, skill_entry_states
    from motet.core.security.lockbox_services import scopes_on_offer

    from motet.core.security.lockbox_services import NARROWING_REASONS

    states = skill_entry_states(str(tenant_id or ""), rec.bundle_id or "", credentials)
    waiting: Dict[str, str] = {}
    narrowed: Dict[str, str] = {}
    lacking: Dict[str, Sequence[str]] = {}
    for row in network["credentials"]:
        found = states.get(str(row.get("name")))
        if found is None:
            continue
        row["state"] = found.state
        if found.state not in (STATE_READY, STATE_UNKNOWN):
            waiting[str(row.get("entry"))] = found.state
        if found.reason in NARROWING_REASONS:
            narrowed[str(row.get("entry"))] = found.reason
        if found.missing_scopes:
            lacking[str(row.get("entry"))] = found.missing_scopes
            row["missing_scopes"] = list(found.missing_scopes)
            row["scopes_not_offered"] = list(
                scopes_on_offer(str(row.get("entry")), found.missing_scopes, str(tenant_id or ""))[1])
    return ({"accounts_note": skill_account_note(rec.skill_id, waiting, lacking, tenant_id=str(tenant_id or ""),
                                                 narrowed=narrowed)}
            if waiting else {})


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    name = params.get("name")
    motet = get_motet_context_optional()
    if motet is None:
        return err("skill activation requires a Motet command context", meta={"name": name})
    try:
        rec = turn_skills_for(motet).resolve(name)
    except SkillRefused as refused:
        return err(f"Skill not activated: {refused}", meta={"name": name})
    credentials = skill_credentials(motet.tenant_id, rec)
    network = network_view(skill_network(motet.tenant_id, rec), credentials)
    accounts = _accounts(motet.tenant_id, rec, credentials, network)
    sink = tool_output_sink()
    if sink is not None:
        sink("stdout", "".join([f"Network: {network['text']}\n",
                                *(f"Uses {c['text']}\n" for c in network["credentials"])]))
    if rec.skill_id in stamped_active_skill_ids(motet.metadata):
        return ok(
            {
                "skill_id": rec.skill_id,
                "name": rec.name,
                "status": "already_active",
                "message": f"Skill '{rec.name}' is already active: its instructions are in this conversation.",
                "network": network,
                "workspace_note": workspace_note(network),
                **accounts,
            }
        )

    try:
        _message, _ref, payload = activate_skill_record(rec)
    except Exception as e:
        logger.warning("activate_skill_load_failed", skill_id=rec.skill_id, path=str(rec.skill_md_path), error=str(e))
        return err(
            f"Failed to activate skill: {e}",
            meta={"skill_id": rec.skill_id, "name": rec.name},
        )
    return ok({**payload, "network": network, "workspace_note": workspace_note(network), **accounts})


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.activate_skill",
        description=(
            "Load the full instructions for one Agent Skill from the available skill catalog. "
            "Call this before following a skill whose catalog entry matches the task. "
            "Returns the skill's SKILL.md instructions and the resources it names, what its commands may reach "
            "on the network, workspace_note (what its workspace has and how to use it: read it before running the "
            "skill's commands), and for a skill that acts as the user at a service whether the user's account is "
            "ready (accounts_note says how to ask when it is not). "
            "Only skills in your catalog activate."
        ),
        func=run,
        tool_schema=Params,
        category="meta",
        keywords=["skill", "agent skill", "activate skill", "SKILL.md"],
        observation_formatter=_fmt,
        presentation={"activity": "Loading a skill"},
    )


__all__ = ["register", "workspace_note"]
