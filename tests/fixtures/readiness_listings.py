"""
Motet - Worker listings for readiness fakes (test fixture)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-18

Description:
    The readiness service lists workers two ways: every registered worker
    (``get_all_workers``) and one tenant's with the platform's
    (``get_tenant_workers``). Seat code reads the one-tenant listing; a
    unit test that holds one tenant's workers answers both from the same
    rows. These helpers give a fake both listings, so each test file does
    not write the pair out.

Dependencies:
    - unittest.mock: the Mock a seat test configures further

Usage:
    from tests.fixtures.readiness_listings import fleet_readiness, listings

    readiness = fleet_readiness()
    readiness.get_all_workers.return_value = {"core_1": info}      # the one-tenant listing answers the same
    fake = SimpleNamespace(**listings(lambda: rows), remove_worker=rows.pop)

Notes:
    - The one-tenant listing ignores the tenant it is asked for: these
      fakes hold one tenant's workers. A test of which tenant is listed
      sets ``get_tenant_workers`` itself.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional
from unittest.mock import Mock


def listings(rows: Callable[[], Dict[str, Any]]) -> Dict[str, Callable[..., Dict[str, Any]]]:
    """Both listings of a readiness fake, answered from ``rows()``."""
    return {"get_all_workers": rows, "get_tenant_workers": lambda _tenant_id=None: rows()}


def fleet_readiness(workers: Optional[Dict[str, Any]] = None) -> Mock:
    """A Mock readiness service whose one-tenant listing answers what its fleet listing is set to."""
    readiness = Mock()
    if workers is not None:
        readiness.get_all_workers.return_value = workers
    readiness.get_tenant_workers.side_effect = lambda _tenant_id=None: readiness.get_all_workers()
    return readiness
