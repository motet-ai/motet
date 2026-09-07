"""
Motet - Turn Suspend Policy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-07

Description:
    Wait policy for the agent turn's long waits. When MOTET_TURN_SUSPEND_WAITS
    is on and the executing command is resumable (a continuation journal is
    active), the loop's model call and tool batch pass suspend=True so the
    worker slot is released for the duration of the child instead of parking
    in BLPOP. Cheap waits (hooks, phases) stay parked regardless — a resume
    slice costs more than a short park.

    The context check matters because the same loop body runs under
    agent_turn, agent_loop (spawn children), and tool_execution (the
    spawn_agents barrier). All three are resumable; suspend=True inside a
    non-resumable command is an authoring error, so the policy is flag AND
    journal-active.

Dependencies:
    - os: MOTET_TURN_SUSPEND_WAITS environment flag

Usage:
    from motet.core.reasoning.react.suspend_policy import suspend_turn_waits

    stream_data = motet.do(model_stream, data=..., suspend=suspend_turn_waits(motet))

Notes:
    - agent_turn, agent_loop, and tool_execution are resumable=True
      (journals always active); this flag flips only the wait policy at
      long waits (model, tool batch, spawn join).
    - The flag is read per call (no import-time caching) so tests can flip it
      with monkeypatch.setenv and workers pick it up per wait.
    - Local compose and EC2 stacks default the flag on. Unset or ``0`` /
      ``off`` parks long waits instead of suspending.
"""

from __future__ import annotations

import os
from typing import Any

_FLAG = "MOTET_TURN_SUSPEND_WAITS"
_TRUTHY = {"1", "true", "yes", "on"}


def turn_suspend_waits_enabled() -> bool:
    """MOTET_TURN_SUSPEND_WAITS is set to a truthy value."""
    return (os.getenv(_FLAG, "") or "").strip().lower() in _TRUTHY


def suspend_turn_waits(motet: Any) -> bool:
    """True when the current long wait should suspend instead of park.

    Requires both the env flag and an active continuation journal on the
    context (the executing command is resumable and this slice may suspend).
    """
    if not turn_suspend_waits_enabled():
        return False
    return getattr(motet, "_continuation_journal", None) is not None
