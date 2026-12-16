"""
Motet - Deploy phases: expand before the new build ships, contract after the seat roll

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-15

Description:
    The phase a migration runs in. ``expand`` adds what the new build needs
    and the previous build ignores; it runs before the new platform starts.
    ``contract`` removes what the previous build reads; it runs once no seat
    runs that build. ``all`` runs both, for a stack with no old seats (the
    local stack, tests). One definition for the platform migrations
    (``motet.core.audit.migrate``) and the stored-data migrations
    (``motet.core.data_migrations``).

Dependencies:
    - none (the migrator image imports it beside the migrations)

Usage:
    from motet.core.deploy_phases import CHOICES, PHASE_EXPAND, selected

    parser.add_argument("--phase", choices=CHOICES, default=PHASE_ALL)
    selected("all")       # None: every phase
    selected("expand")    # "expand"
    selected("expnad")    # ValueError

Notes:
    - Nothing else may spell a phase: a misspelt one would run nothing.
"""

from __future__ import annotations

from typing import Optional

PHASE_EXPAND = "expand"
PHASE_CONTRACT = "contract"
PHASE_ALL = "all"
PHASES = (PHASE_EXPAND, PHASE_CONTRACT)
CHOICES = (PHASE_EXPAND, PHASE_CONTRACT, PHASE_ALL)


def selected(phase: Optional[str]) -> Optional[str]:
    """The one phase ``phase`` names, or None for every phase (``all`` or None); raises for anything else."""
    if phase is None or phase == PHASE_ALL:
        return None
    if phase not in PHASES:
        raise ValueError(f"a deploy phase is one of {CHOICES}, not {phase!r}")
    return phase


__all__ = ["CHOICES", "PHASES", "PHASE_ALL", "PHASE_CONTRACT", "PHASE_EXPAND", "selected"]
