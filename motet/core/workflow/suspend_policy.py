"""
Motet - Workflow Suspend Policy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-08

Description:
    Wait policy for workflow_execution (and resume_workflow) step waits.
    When MOTET_WORKFLOW_SUSPEND_WAITS is on and the executing command is
    resumable (a continuation journal is active), step do / level join
    pass suspend=True so the worker slot is released for the duration of
    the child instead of parking in BLPOP. Domain suspend (PAUSED for
    handback, elicitation, confirmation, OAuth, operator) is unchanged
    and still completes the command.

Dependencies:
    - motet.core.commands.suspend_policy: shared flag + journal check
    - os: MOTET_WORKFLOW_SUSPEND_WAITS environment flag

Usage:
    from motet.core.workflow.suspend_policy import suspend_workflow_waits

    result = motet.do(step_cmd, data=..., suspend=suspend_workflow_waits(motet))

Notes:
    - workflow_execution and resume_workflow are resumable=True (journals
      always active); this flag flips only the wait policy at step waits.
    - The flag is read per call (no import-time caching) so tests can flip
      it with monkeypatch.setenv and workers pick it up per wait.
    - Local compose and EC2 stacks default the flag on. Unset or ``0`` /
      ``off`` parks step waits instead of suspending.
    - suspend=True inside a non-resumable command is an authoring error,
      so the policy is flag AND journal-active.
"""

from __future__ import annotations

from typing import Any

from motet.core.commands.suspend_policy import env_flag_enabled, suspend_waits_if

_FLAG = "MOTET_WORKFLOW_SUSPEND_WAITS"


def workflow_suspend_waits_enabled() -> bool:
    """MOTET_WORKFLOW_SUSPEND_WAITS is set to a truthy value."""
    return env_flag_enabled(_FLAG)


def suspend_workflow_waits(motet: Any) -> bool:
    """True when the current step wait should suspend instead of park.

    Requires both the env flag and an active continuation journal on the
    context (the executing command is resumable and this slice may suspend).
    """
    return suspend_waits_if(motet, _FLAG)
