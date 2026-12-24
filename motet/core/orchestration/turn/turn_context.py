"""
Motet - Agent Turn Context

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Which keys of an agent turn come from whom. A turn's data holds only
    what the caller asks for, typed: ``context`` (``TurnOptions``) and
    ``overrides`` (``TurnOverrides``), each refusing any other key, whoever
    calls: a chat request, a scheduled turn, a workflow step, a bundle's
    ``motet.agents.turn`` or the command API. What Motet
    itself knows about the turn (the person's roles, the surface, the memory
    policy, whether approvals can wait, the agent whose oversight settings
    apply, the handoff chain, the transcript's primary agent, the tool
    filter) travels only on the turn command's
    metadata (``TURN_STAMP_KEYS``), written by Motet's own code: the chat
    and OpenAI-compatible routes (``split_turn_context``), ``core.handoff``,
    the grant check (roles) and the turn itself. ``strip_turn_stamps``
    removes them from metadata that bundle code, a workflow step or a
    schedule supplies.

    ``turn_context`` builds the turn's working context from the two: the
    caller's options and overrides, then the stamps and schedule settings on
    the command's metadata. ``turn_request`` turns a route's server-built
    options into the typed fields.

Dependencies:
    - motet.core.commands.command_data_classes: TurnOptions, TurnOverrides and the delegated key sets
    - structlog: the stripped-stamps log line

Usage:
    from motet.core.orchestration.turn.turn_context import split_turn_context, turn_context

    options, stamps = split_turn_context(server_context)      # the chat route, before dispatch
    context, overrides, contract = turn_request(options)
    effective = turn_context(data.context, data.overrides, command_metadata, has_parent=False)

Notes:
    - The caller's model choice, temperature and limits are options; a limit
      only lowers the agent's (``agent_turn._lowered_limit``).
    - ``tool_filter_metadata``, ``handoffs`` and ``oversight_agent_id`` are
      never read from metadata: the turn sets its own from the agent
      (``agent_turn``).
    - ``conversation_primary_agent_id`` counts only for a turn with a parent
      command; a root turn names itself.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

import structlog

from motet.core.commands.command_data_classes import (
    HANDOFF_CONTEXT_KEYS,
    OVERSIGHT_CONTEXT_KEYS,
    SCHEDULE_CONTEXT_KEYS,
    TOOL_FILTER_CONTEXT_KEYS,
    TurnOptions,
    TurnOverrides,
)
from motet.core.oversight.oversight_agent import OVERSIGHT_AGENT_KEY

logger = structlog.get_logger(__name__)

# What a chat request's ``context`` field may set.
REQUEST_CONTEXT_KEYS = frozenset(
    {"mode", "page_context", "handback_tools", "handback_tool_names", "output_contract", "max_tools"}
)
# Model choice, temperature and the turn limits: a request's ``overrides``.
TURN_OVERRIDE_KEYS: Tuple[str, ...] = tuple(TurnOverrides.model_fields)
# Everything the caller may ask of a turn: its options, its overrides and its output contract.
TURN_OPTION_KEYS = set(TurnOptions.model_fields) | set(TURN_OVERRIDE_KEYS) | {"output_contract"}

# What only Motet's own code writes, on the turn command's metadata.
TURN_STAMP_KEYS: Tuple[str, ...] = (
    "principal_roles", "role", "surface_id", "memory_agent_scope_mode", "memory_tools_starting",
    "conversation_primary_agent_id", "asked_by", "mentions", *OVERSIGHT_CONTEXT_KEYS, *HANDOFF_CONTEXT_KEYS, *TOOL_FILTER_CONTEXT_KEYS,
)

# Read from the command's metadata into the turn: the stamps (less what the turn sets itself) and the schedule's
# settings (agent and model).
_FROM_METADATA = tuple(
    key for key in dict.fromkeys((*SCHEDULE_CONTEXT_KEYS, *TURN_STAMP_KEYS))
    if key not in ("handoffs", "asked_by", "mentions", OVERSIGHT_AGENT_KEY, *TOOL_FILTER_CONTEXT_KEYS)
)


def split_turn_context(context: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """A route's server-built context as ``(options, stamps)``: the turn's ``context`` and its metadata."""
    options = {key: value for key, value in context.items() if key in TURN_OPTION_KEYS}
    stamps = {key: value for key, value in context.items() if key in TURN_STAMP_KEYS and value is not None}
    return options, stamps


def strip_turn_stamps(
    metadata: Optional[Dict[str, Any]], *, source: str, keep: Tuple[str, ...] = ()
) -> Dict[str, Any]:
    """``metadata`` from outside Motet's own code without the turn's stamps (logged when any were there).

    ``keep`` names stamps the source may set because the turn checks them itself (a schedule's surface).
    """
    given = dict(metadata or {})
    stripped = [key for key in TURN_STAMP_KEYS if key not in keep]
    found = sorted(key for key in given if key in stripped)
    if found:
        logger.warning("turn_stamps_stripped", source=source, keys=found)
    return {key: value for key, value in given.items() if key not in stripped}


def turn_request(options: Dict[str, Any]) -> Tuple[TurnOptions, Optional[TurnOverrides], Any]:
    """A route's options (``split_turn_context``) as the turn's ``context``, ``overrides`` and output contract."""
    overrides = {key: options[key] for key in TURN_OVERRIDE_KEYS if options.get(key) is not None}
    context = TurnOptions(**{key: options[key] for key in TurnOptions.model_fields if options.get(key) is not None})
    return context, (TurnOverrides(**overrides) if overrides else None), options.get("output_contract")


def turn_context(
    options: Optional[TurnOptions],
    overrides: Optional[TurnOverrides],
    metadata: Optional[Dict[str, Any]],
    *,
    has_parent: bool,
) -> Dict[str, Any]:
    """The turn's working context: the caller's options and overrides, then the stamps and schedule settings on
    its metadata."""
    context: Dict[str, Any] = {}
    for given in (options, overrides):
        if given is not None:
            context.update(given.model_dump(exclude_none=True))
    for key in _FROM_METADATA:
        value = (metadata or {}).get(key)
        if value is not None and key not in context:
            context[key] = value
    if not has_parent:
        context.pop("conversation_primary_agent_id", None)
    return context


__all__ = [
    "REQUEST_CONTEXT_KEYS",
    "TURN_OPTION_KEYS",
    "TURN_OVERRIDE_KEYS",
    "TURN_STAMP_KEYS",
    "split_turn_context",
    "strip_turn_stamps",
    "turn_context",
    "turn_request",
]
