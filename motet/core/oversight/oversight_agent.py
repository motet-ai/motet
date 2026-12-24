"""
Motet - Oversight agent: the agent whose oversight settings apply to a command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    An organization sets its oversight per agent: tool rules, content
    checks, the provider-tool setting and the action record's scope. The
    agent those settings are read by is carried on a command's metadata as
    ``oversight_agent_id`` (``OVERSIGHT_AGENT_KEY``).

    ``core.agent_turn`` writes it, to the agent it has loaded and checked
    the caller's role for, and every command that turn starts inherits it:
    its tool calls, its sub-agents, a workflow it runs and that workflow's
    loop steps. An agent the turn calls (a hand-off, a workflow's agent
    step, ``motet.agents.turn``) runs a turn of its own, which writes its
    own agent, so a called agent works under its own settings and the
    caller is back under its own afterwards. A command no agent's turn
    started carries no oversight agent and is held to the project's and
    the organization's settings.

    The key is one of Motet's turn stamps
    (``motet.core.orchestration.turn.turn_context.TURN_STAMP_KEYS``): a
    bundle's command metadata, a schedule's context and a turn hook cannot
    set it. ``agent_id`` and ``parent_agent_id`` on the same metadata are
    labels for the stream and the transcript, and choose no setting.

    A suspended turn and a paused workflow run keep the oversight agent on
    their checkpoint (``current_oversight_agent`` when the checkpoint is
    made); the resume, a new root command, puts it back
    (``carry_oversight_agent``).

Dependencies:
    - motet.core.commands.context: the running command, for ``current_oversight_agent``

Usage:
    from motet.core.oversight.oversight_agent import oversight_agent_id

    effect_for(tenant_rules(motet.tenant_id), tool_name, project_id=motet.project_id,
               agent_id=oversight_agent_id(motet))

Notes:
    - Imports nothing at module level: the key lists in
      ``motet.core.commands.command_data_classes`` import the key.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

# The agent whose oversight settings apply to a command. Written by core.agent_turn only.
OVERSIGHT_AGENT_KEY = "oversight_agent_id"


def oversight_agent_of(metadata: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The oversight agent a command's metadata carries, or None."""
    value = metadata.get(OVERSIGHT_AGENT_KEY) if isinstance(metadata, Mapping) else None
    return str(value) if value else None


def oversight_agent_id(motet: Any) -> Optional[str]:
    """The agent whose oversight settings apply to a command context: the one whose turn it is part of.

    None for a command no agent's turn started, which is held to the
    project's and the organization's settings.
    """
    command = getattr(motet, "_command", None)
    return oversight_agent_of(getattr(getattr(command, "distributed_context", None), "metadata", None))


def current_oversight_agent() -> Optional[str]:
    """The running command's oversight agent; None outside a command.

    A turn's checkpoint and a workflow run's both record it when they are
    made, so a resume, which is a new root command, can carry it on.
    """
    from motet.core.commands.context import get_motet_context_optional

    return oversight_agent_id(get_motet_context_optional())


def carry_oversight_agent(context: Any, agent_id: Optional[str]) -> None:
    """Set a command context's oversight agent to the one its checkpoint kept; none when it kept none.

    Called where a suspended turn or a paused workflow run is resumed as a
    new command, so the resumed work is held to the same agent's settings
    as the work before the pause.
    """
    if context is None:
        return
    metadata = dict(getattr(context, "metadata", None) or {})
    metadata.pop(OVERSIGHT_AGENT_KEY, None)
    if agent_id:
        metadata[OVERSIGHT_AGENT_KEY] = str(agent_id)
    context.metadata = metadata


__all__ = [
    "OVERSIGHT_AGENT_KEY",
    "carry_oversight_agent",
    "current_oversight_agent",
    "oversight_agent_id",
    "oversight_agent_of",
]
