"""
Motet - Shared Suspend Wait Policy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-09-08

Description:
    Shared wait-policy primitives for resumable commands. A long wait
    suspends only when an env flag is on and the executing command has an
    active continuation journal. Turn and workflow wrappers keep their own
    flag names so the two surfaces can be flipped independently.

Dependencies:
    - os: MOTET_* wait-policy flags

Usage:
    from motet.core.commands.suspend_policy import env_flag_enabled, suspend_waits_if

    if suspend_waits_if(motet, "MOTET_TURN_SUSPEND_WAITS"):
        motet.do(child, data=..., suspend=True)

Notes:
    - Flags are read per call (no import-time caching) so tests can flip
      them with monkeypatch.setenv and workers pick them up per wait.
    - Unset or ``0`` / ``off`` parks. Truthy values are 1 / true / yes / on.
    - suspend=True inside a non-resumable command is an authoring error,
      so the check is flag AND journal-active.
"""

from __future__ import annotations

import os
from typing import Any

_TRUTHY = {"1", "true", "yes", "on"}


def env_flag_enabled(name: str) -> bool:
    """True when the named env var is a truthy wait-policy value."""
    return (os.getenv(name, "") or "").strip().lower() in _TRUTHY


def journal_active(motet: Any) -> bool:
    """True when the executing command has a continuation journal."""
    return getattr(motet, "_continuation_journal", None) is not None


def suspend_waits_if(motet: Any, flag: str) -> bool:
    """True when this wait should suspend instead of park.

    Requires both the named env flag and an active continuation journal.
    """
    return env_flag_enabled(flag) and journal_active(motet)
