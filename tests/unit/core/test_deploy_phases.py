"""
Motet - Deploy phases have one spelling (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-15

Description:
    ``expand``, ``contract`` and ``all`` are the only phases: ``all`` (or
    none) means every phase, and anything else raises, in the stored-data
    runner and the platform migrations alike, rather than silently running
    nothing.

Dependencies:
    - motet.core.deploy_phases, motet.core.data_migrations.runner, motet.core.audit.migrate

Usage:
    pytest tests/unit/core/test_deploy_phases.py -q
"""

from __future__ import annotations

import pytest

from motet.core import deploy_phases

pytestmark = pytest.mark.unit


def test_a_phase_is_one_of_three_spellings() -> None:
    assert deploy_phases.selected(None) is None and deploy_phases.selected("all") is None
    assert deploy_phases.selected("expand") == "expand" and deploy_phases.selected("contract") == "contract"
    with pytest.raises(ValueError, match="expnad"):
        deploy_phases.selected("expnad")


def test_a_misspelt_phase_runs_nothing_nowhere() -> None:
    from motet.core.audit import migrate
    from motet.core.data_migrations.runner import run_migrations

    with pytest.raises(ValueError, match="expnad"):
        run_migrations(object(), object(), apply=False, registry=[], phase="expnad")
    with pytest.raises(ValueError, match="expnad"):
        migrate.upgrade("postgresql://nowhere/db", phase="expnad", retries=1)
