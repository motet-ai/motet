"""
Motet - Suspend Wait Policy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Wait policy for resumable commands. A long wait suspends (releases the
    worker slot for the duration of the child) instead of parking in BLPOP
    only when its surface's env flag is on and the executing command has an
    active continuation journal.

    Two surfaces, flipped independently:
    - ``suspend_turn_waits`` (``MOTET_TURN_SUSPEND_WAITS``): the agent loop's
      model call and tool batch, and the ``core.spawn_agents`` join. The loop
      body runs under ``agent_turn``, ``agent_loop`` (spawn children) and
      ``tool_execution`` (the spawn barrier), all resumable. Cheap waits
      (hooks, phases) stay parked: a resume slice costs more than a short park.
    - ``suspend_workflow_waits`` (``MOTET_WORKFLOW_SUSPEND_WAITS``):
      ``workflow_execution`` / ``resume_workflow`` step ``do`` and level
      ``join``. Domain suspension (PAUSED for handback, elicitation,
      confirmation, OAuth, operator) is unchanged and completes the command.

Dependencies:
    - motet.core.utils.env: env_flag for the MOTET_* wait-policy flags

Usage:
    from motet.core.commands.suspend_policy import suspend_turn_waits, suspend_workflow_waits

    stream_data = motet.do(model_stream, data=..., suspend=suspend_turn_waits(motet))
    result = motet.do(step_cmd, data=..., suspend=suspend_workflow_waits(motet))

Notes:
    - Flags are read per call (no import-time caching) so tests can flip
      them with monkeypatch.setenv and workers pick them up per wait.
    - Local compose and EC2 stacks default both flags on. Unset or ``0`` /
      ``off`` parks. Truthy values are 1 / true / yes / on.
    - suspend=True inside a non-resumable command is an authoring error,
      so the check is flag AND journal-active.
"""

from __future__ import annotations

from typing import Any

from motet.core.utils.env import env_flag

TURN_SUSPEND_WAITS_FLAG = "MOTET_TURN_SUSPEND_WAITS"
WORKFLOW_SUSPEND_WAITS_FLAG = "MOTET_WORKFLOW_SUSPEND_WAITS"


def journal_active(motet: Any) -> bool:
    """True when the executing command has a continuation journal."""
    return getattr(motet, "_continuation_journal", None) is not None


def suspend_waits_if(motet: Any, flag: str) -> bool:
    """True when this wait should suspend instead of park.

    Requires both the named env flag and an active continuation journal.
    """
    return env_flag(flag) and journal_active(motet)


def suspend_turn_waits(motet: Any) -> bool:
    """True when the agent loop's current long wait should suspend instead of park."""
    return suspend_waits_if(motet, TURN_SUSPEND_WAITS_FLAG)


def suspend_workflow_waits(motet: Any) -> bool:
    """True when the current workflow step wait should suspend instead of park."""
    return suspend_waits_if(motet, WORKFLOW_SUSPEND_WAITS_FLAG)
