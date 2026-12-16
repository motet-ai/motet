"""
Motet SDK - Roundtable Example: roster Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    List the agents the facilitator may invite, so speaker selection is
    grounded in the agent registry rather than guessed, and leaves out the
    agents the bundle's permissions would refuse. Returns each agent's
    id and description, which is what the facilitator reasons over when it
    decides who is best placed to answer the question in front of it.

Dependencies:
    - motet_sdk: @motet.tool, get_motet_context
    - MotetContext.agents.list → agent registry

Usage:
    roundtable.roster()
    roundtable.roster(bundle="roundtable")

Notes:
    - Excludes the facilitator itself; inviting yourself is a loop, not a panel.
    - Lists only agents invite can reach: this bundle's own and the
      platform's (``core.*``). Another bundle's agents need that bundle in
      roundtable-tools' ``depends_on``; add its namespace to
      ``_INVITABLE_NAMESPACES`` with it.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from motet_sdk import get_motet_context, motet
from motet_sdk.bundle_types import namespace_of

_FACILITATOR_ID = "roundtable.facilitator"
# invite reaches agents of the bundles in roundtable-tools' depends_on (the
# roundtable app half) and the platform's own (namespace ""). A seat refuses
# any other bundle's agent, so roster does not offer one.
_INVITABLE_NAMESPACES = ("", "roundtable")


class RosterParams(BaseModel):
    """Input for roster."""

    bundle: Optional[str] = Field(
        default=None,
        description="Only list agents from this bundle (e.g. 'roundtable'). Omit for every agent you can invite.",
    )


def _fmt(res: Dict[str, Any]) -> str:
    return f"roster(count={res.get('count', 0)})"


def _as_dict(item: Any) -> Dict[str, Any]:
    return item if isinstance(item, dict) else {}


@motet.tool(
    description=(
        "List the agents you can invite to speak, with their ids and descriptions. "
        "Call this before roundtable.invite so you choose a real agent id; do not "
        "guess ids. Accepts 'bundle' (string, optional) to list only one bundle's "
        "agents. Returns the agents with their ids and descriptions."
    ),
    name="roster",
    schema=RosterParams,
    observation_formatter=_fmt,
    category="roundtable",
    cost_class="low",
    keywords=["who can speak", "available agents", "panel roster", "invite list"],
)
def roster(params: Dict[str, Any]) -> Dict[str, Any]:
    """Return invitable agents (id + description) from the agent registry."""
    parsed = RosterParams(**(params or {}))

    try:
        ctx = get_motet_context()
    except Exception:
        ctx = None

    if ctx is None or not getattr(ctx, "agents", None):
        return {"agents": [], "count": 0, "error": "Agent registry not available in current context."}

    try:
        listed = ctx.agents.list()
    except Exception as exc:
        return {"agents": [], "count": 0, "error": f"Agent list failed: {exc}"}

    agents: List[Dict[str, str]] = []
    for item in listed or []:
        dumped = _as_dict(item)
        # The qualified id (<bundle>.<agent>) is what invite takes; agent_id is the bare one.
        agent_id = str(dumped.get("qualified_id") or dumped.get("agent_id") or "").strip()
        if not agent_id or agent_id == _FACILITATOR_ID:
            continue
        if namespace_of(agent_id) not in _INVITABLE_NAMESPACES:
            continue
        if parsed.bundle and not agent_id.startswith(f"{parsed.bundle}."):
            continue
        agents.append(
            {
                "agent_id": agent_id,
                "display_name": str(dumped.get("display_name") or ""),
                "description": str(dumped.get("description") or ""),
            }
        )

    agents.sort(key=lambda a: a["agent_id"])
    return {"agents": agents, "count": len(agents)}
