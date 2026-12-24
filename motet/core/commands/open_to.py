"""
Motet - Who can use a command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-17

Description:
    A core command says who can use it, in its own definition:
    ``@motet.command(open_to=...)``, or the ``open_to`` attribute of a
    class-based command. To use a command is to ask for it by name from
    outside Motet's own code. The three levels, each wider than the one
    before:

    - ``OpenTo.INTERNAL``: nobody. Only Motet's own code sends it (for a
      member's upload, say). A core command that states no level is internal.
    - ``OpenTo.AUTHORS``: whoever writes something Motet runs, inside it: a
      workflow step, an agent's turn hook, a bundle's code.
    - ``OpenTo.MEMBERS``: any member, anywhere. The execute route, a
      schedule, and every place ``AUTHORS`` covers.

    Every place that turns a written name into a command finds the command
    its own way and then asks ``open_to_refusal`` with the level that place
    needs:

    - ``POST /api/v1/commands/{type}/execute``: ``MEMBERS`` (a platform
      admin runs any command there, and the route does not ask)
    - a schedule, when it is made and when it fires: ``MEMBERS``
      (``schedule_target_refusal``)
    - a workflow step: ``AUTHORS`` (``workflow.utils.step_command``)
    - an agent's turn hook: ``AUTHORS`` (``orchestration.turn.hook_resolve``)
    - a bundle's code: ``AUTHORS`` (``bundles.process.servicer``), besides
      what its manifest declares

    Motet's own code imports a command and sends it, and never asks.

Dependencies:
    - motet.core.commands.command_type_registry: each command's level, on
      its registration (looked up by ``schedule_target_refusal`` only)

Usage:
    from motet.core.commands.open_to import OpenTo, open_to_refusal

    @motet.command(open_to=OpenTo.MEMBERS)
    def agent_list(data: AgentListData) -> Dict[str, Any]: ...

    reason = open_to_refusal(registration, needs=OpenTo.AUTHORS)   # a sentence, or None

Notes:
    - ``open_to_refusal`` takes the command that was found, never the name
      that was written, so a short name cannot pass for another command.
    - A bundle's command is registered as ``MEMBERS`` whatever its
      definition says: its targeting, the tenant's install and the calling
      bundle's manifest decide who runs it.
    - This says who can use a command. Whose work a command is, and
      whether the data it names is theirs, is the user grant's and the
      command's own check (``motet.core.tenancy.caller``).
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from motet.core.commands.command_type_registry import CommandRegistration

CORE_PREFIX = "core."


class OpenTo(str, Enum):
    """Who can use a core command (ask for it by name outside Motet's own code), narrowest first."""

    INTERNAL = "internal"
    AUTHORS = "authors"
    MEMBERS = "members"


_REACH = {level: reach for reach, level in enumerate(OpenTo)}


def open_to_refusal(registration: "CommandRegistration", *, needs: OpenTo) -> Optional[str]:
    """Why the command cannot be used in a place that needs ``needs``, or None when it can."""
    level = registration.open_to
    if _REACH[level] >= _REACH[needs]:
        return None
    if level is OpenTo.AUTHORS:
        return (f"{registration.command_type} runs only inside something you write: a workflow step, an agent's "
                "turn hook or a bundle's code")
    return f"{registration.command_type} is internal: only Motet itself sends it"


def schedule_target_refusal(command_type: str) -> Optional[str]:
    """Why a schedule may not run ``command_type`` (a full name), or None when it may.

    The platform worker sends a schedule's target under the schedule's
    organization with no gateway stamp, which the worker-side caller checks
    read as the platform acting for that organization. So this has no
    exception for a platform admin, and a core name no command answers to is
    refused. A bundle's command is the tenant's install's to decide.
    """
    if not command_type.startswith(CORE_PREFIX):
        return None
    from motet.core.commands.command_type_registry import command_type_registry
    from motet.core.commands.distributed import DistributedCommand

    DistributedCommand._ensure_commands_registered()
    registration = command_type_registry.get(command_type)
    if registration is None:
        return f"{command_type} cannot be scheduled: it is not a core command"
    refused = open_to_refusal(registration, needs=OpenTo.MEMBERS)
    return f"{refused}, so it cannot be scheduled" if refused else None


__all__ = ["CORE_PREFIX", "OpenTo", "open_to_refusal", "schedule_target_refusal"]
