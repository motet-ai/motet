"""
Motet - MCP Server Instance Scope Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    A package's declared scope is the widest an organization may choose:
    Playwright (one per person per conversation) offers only itself, a
    project-wide server offers each person and the shorter lifetimes, and
    a wider share or a longer life is refused with the reason. An
    organization's own server takes any share and either lifetime, except
    where the instance rules say no (a person's token is never
    shared). A server.yaml that names neither runs the defaults.

Dependencies:
    - pytest
    - motet.core.mcp.instance_scope: the module under test

Usage:
    pytest tests/unit/core/mcp/test_instance_scope.py -q
"""

from __future__ import annotations

import pytest

from motet.core.mcp.instance_scope import InstanceScope, scope_choices, scope_problem

pytestmark = pytest.mark.unit

PLAYWRIGHT = {"visibility": "user", "lifecycle_duration": "conversation", "state_model": "stateful",
              "credential_scope": "project"}
WEATHER = {"visibility": "project", "lifecycle_duration": "permanent"}


def _pairs(choices):
    return [(c.share, c.lifetime) for c in choices]


def test_a_package_offers_only_its_own_scope_and_narrower_ones() -> None:
    assert _pairs(scope_choices(InstanceScope.of(PLAYWRIGHT), PLAYWRIGHT)) == [("user", "conversation")]
    assert _pairs(scope_choices(InstanceScope.of(WEATHER), WEATHER)) == [
        ("project", "permanent"), ("project", "idle_timeout"), ("project", "conversation"),
        ("user", "permanent"), ("user", "idle_timeout"), ("user", "conversation")]


def test_a_wider_share_or_a_longer_life_is_refused_with_the_reason() -> None:
    floor = InstanceScope.of(PLAYWRIGHT)
    assert "shared more widely" in scope_problem(InstanceScope("project", "conversation"), floor, PLAYWRIGHT)
    assert "lives longer" in scope_problem(InstanceScope("user", "idle_timeout"), floor, PLAYWRIGHT)
    assert "lifetime is idle_timeout or conversation" in scope_problem(
        InstanceScope("project", "task"), InstanceScope.of(WEATHER), WEATHER)
    assert scope_problem(InstanceScope("user", "conversation"), floor, PLAYWRIGHT) == ""


def test_an_organizations_own_server_takes_any_share_and_either_lifetime() -> None:
    assert len(scope_choices(InstanceScope.own_server_floor())) == 6
    # A person's own token is never shared.
    person = {"credential_scope": "user"}
    assert _pairs(scope_choices(InstanceScope.own_server_floor(), person)) == [
        ("user", "idle_timeout"), ("user", "conversation")]
    assert "USER visibility" in scope_problem(InstanceScope.own_server_floor(), InstanceScope.own_server_floor(),
                                              person)


def test_a_server_that_names_neither_runs_the_managers_defaults() -> None:
    assert InstanceScope.of({}) == InstanceScope("project", "permanent")
    assert InstanceScope("user", "conversation").words() == "each person in a project, one per conversation"
