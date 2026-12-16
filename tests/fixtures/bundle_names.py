"""
Motet - Installed Bundle Names Fixture

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Gives a unit test the installed catalog ``motet.core.bundles.bundle_names``
    reads: which bundle serves each name, for every tenant, without a
    registry in Redis.

Dependencies:
    - motet.core.bundles.bundle_names: the index this replaces

Usage:
    from tests.fixtures.bundle_names import serve_names

    serve_names(monkeypatch, {"sales.lookup": "sales-tools"})

Notes:
    - ``tests/unit/conftest.py`` drops the cached index around every test.
"""

from __future__ import annotations

from typing import Any, Dict


def serve_names(monkeypatch: Any, index: Dict[str, str]) -> None:
    """Make ``index`` (``{name: bundle}``) the installed catalog ``bundle_names`` reads, for every tenant."""
    from motet.core.bundles import bundle_names

    monkeypatch.setattr(bundle_names, "_read", lambda tenant_id: dict(index))
    bundle_names.invalidate()
