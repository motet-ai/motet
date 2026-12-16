"""
Motet - Tests for the level in force a Lockbox use row carries

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    Each use row the Lockbox API sends carries ``in_force``: the level a use
    with a level is used at now, by the rules ``Lockbox._resolve`` judges a
    use by. The screens show it and never work it out again. These tests
    hold it for the agent's own code, a skills bundle, a schedule, the
    organization's narrowing and a changed service.

Dependencies:
    - motet.interfaces.api.v1.lockbox: ``_uses``, the rows a Lockbox response carries

Usage:
    pytest tests/unit/interfaces/api/test_lockbox_use_rows.py -q

Notes:
    - No Valkey: the described entry is a stand-in with its use records.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.security.lockbox_services import Narrowing, ServiceStamp
from motet.interfaces.api.v1 import lockbox as api

pytestmark = pytest.mark.unit

SKILLS = {"consumer": "bundle:gh-skills", "bundle_type": "skills", "access": "write"}


def _rows(uses: List[Dict[str, Any]], *, narrowing: Any = None, stamp: Any = None,
          targets: Any = None) -> Dict[str, Dict[str, Any]]:
    described = SimpleNamespace(uses=uses)
    return {row["consumer"]: row for row in api._uses(described, targets or {}, [SKILLS], stamp, narrowing)}


def _use(consumer: str, **extra: Any) -> Dict[str, Any]:
    return {"consumer": consumer, "project_id": "default", "allowed": True, "on": True, **extra}


def test_each_use_with_a_level_says_the_level_it_is_used_at_now() -> None:
    rows = _rows([_use("conversation:c1", access="write"), _use("bundle:gh-skills", access="write", asked="write"),
                  _use("schedule:s1", access="write", target="t1"), _use("mcp:github"),
                  _use("conversation:c2", access="write", on=False)], targets={"s1": "t1"})
    assert {c: r["in_force"] for c, r in rows.items()} == {
        "conversation:c1": "write", "bundle:gh-skills": "write", "schedule:s1": "write", "mcp:github": "",
        "conversation:c2": ""}


def test_held_to_read_and_refused_uses_say_so() -> None:
    held = _rows([_use("conversation:c1", access="write"), _use("bundle:gh-skills", access="write", asked="write")],
                 narrowing=Narrowing(read_only=True))
    assert [r["in_force"] for r in held.values()] == ["read", "read"]
    refused = _rows([_use("conversation:c1", access="write"), _use("bundle:gh-skills", access="write", asked="write")],
                    narrowing=Narrowing(not_for_agent_code=True))
    assert (refused["conversation:c1"]["in_force"], refused["bundle:gh-skills"]["in_force"]) == ("", "write")


def test_a_changed_schedule_or_service_is_in_force_at_nothing() -> None:
    stale = _rows([_use("schedule:s1", access="read", target="before")], targets={"s1": "now"})
    assert (stale["schedule:s1"]["stale"], stale["schedule:s1"]["in_force"]) == (True, "")
    unknown = _rows([_use("schedule:s9", access="read", target="t")])
    assert unknown["schedule:s9"]["in_force"] == ""
    moved = _rows([_use("conversation:c1", access="read", service_revision=1, service_generation="g")],
                  stamp=ServiceStamp(generation="g", revision=2))
    assert (moved["conversation:c1"]["service_changed"], moved["conversation:c1"]["in_force"]) == (True, "")
