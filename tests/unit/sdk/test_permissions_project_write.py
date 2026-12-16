"""
Motet - The memory permission's project_write level (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
    ``memory: project_write`` includes ``read_write`` and adds a bundle's
    project facts; ``read_write`` never implies it. The upcall check reads
    ``scope: project`` on ``memory.store`` and ``memory.forget``.

Dependencies:
    - motet_sdk.permissions: parse_permissions, refusal, upcall_refusal

Usage:
    pytest tests/unit/sdk/test_permissions_project_write.py -q

Notes:
    - The pure policy only: the seat's servicer and the runtime helper ask
      these same functions.
"""

from __future__ import annotations

import pytest

from motet_sdk import permissions as policy


def _declared(level: str) -> policy.Permissions:
    declared, problems = policy.parse_permissions({"permissions": {"memory": level}})
    assert problems == []
    return declared


def test_project_write_is_a_memory_level_above_read_write() -> None:
    assert policy.LEVEL_AREAS["memory"] == ("none", "read", "read_write", "project_write")
    assert _declared("project_write").memory == policy.PROJECT_WRITE


@pytest.mark.parametrize("need", ["read", "read_write", "project_write"])
def test_project_write_covers_every_memory_level(need: str) -> None:
    assert policy.refusal("crm", "memory", permissions=_declared("project_write"), level=need) is None


def test_read_write_never_implies_project_write() -> None:
    reason = policy.refusal("crm", "memory", permissions=_declared("read_write"), level="project_write")
    assert reason and "memory project_write" in reason and "read_write" in reason
    assert policy.refusal("crm", "memory", permissions=_declared("read_write"), level="read_write") is None


@pytest.mark.parametrize("method", ["memory.store", "memory.forget"])
def test_an_upcall_with_project_scope_needs_project_write(method: str) -> None:
    params = {"call": "c1", "text": "Our fiscal year starts in April", "scope": "project"}
    refused = policy.upcall_refusal("crm", method, params, permissions=_declared("read_write"))
    assert refused is not None and refused[0] == "memory"
    assert policy.upcall_refusal("crm", method, params, permissions=_declared("project_write")) is None
    person = {"call": "c1", "text": "x"}
    assert policy.upcall_refusal("crm", method, person, permissions=_declared("read_write")) is None


def test_recall_needs_read_whatever_the_scope() -> None:
    assert policy.upcall_refusal("crm", "memory.recall", {"call": "c1", "scope": "project"},
                                 permissions=_declared("read")) is None
