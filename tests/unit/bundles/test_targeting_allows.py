"""
Motet - Bundle targeting check tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    ``registry_views.targeting_allows`` is the one check of a bundle's
    targeting: empty targeting is global; a non-empty tenant or project list
    must name the caller's id (tenant ids compare lower case); a caller
    without the id fails the list unless the check is a listing filter
    (``unset_matches``, Manage's All Tenants).

Dependencies:
    - pytest
    - motet.core.bundles.registry_views

Usage:
    pytest tests/unit/bundles/test_targeting_allows.py -q

Notes:
    - The skills and commands APIs, core.workflow_list and the Manage
      selector all call this function.
"""

from __future__ import annotations

import pytest

from motet.core.bundles.registry_views import targeting_allows

TARGET = {"tenant_ids": ["Acme"], "project_ids": ["default"]}


@pytest.mark.parametrize("targeting", [None, {}, {"tenant_ids": [], "project_ids": []}])
def test_empty_targeting_is_global(targeting) -> None:
    assert targeting_allows(targeting, tenant_id=None, project_id=None)


def test_a_named_tenant_and_project_pass_whatever_the_tenant_case() -> None:
    assert targeting_allows(TARGET, tenant_id="acme", project_id="default")
    assert targeting_allows(TARGET, tenant_id="ACME", project_id="default")


def test_another_tenant_or_project_fails() -> None:
    assert not targeting_allows(TARGET, tenant_id="beta", project_id="default")
    assert not targeting_allows(TARGET, tenant_id="acme", project_id="other")


def test_a_caller_without_the_id_fails_an_access_check() -> None:
    assert not targeting_allows(TARGET, tenant_id=None, project_id="default")
    assert not targeting_allows(TARGET, tenant_id="acme", project_id="")


def test_a_listing_filter_without_a_selection_matches() -> None:
    assert targeting_allows(TARGET, tenant_id=None, project_id=None, unset_matches=True)
    assert not targeting_allows(TARGET, tenant_id="beta", project_id=None, unset_matches=True)
