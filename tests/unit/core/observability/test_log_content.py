"""
Motet - Seat log content screening tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    ``screen_lines`` (``motet.core.observability.log_content``): an admin
    sees every metadata line and the content lines (bundle, mcp,
    workspace) of their own commands; another person's content inside a
    case covering that person (one access row per person, basis case) or
    with a reason for the one command the read names (basis reason), never
    a reason for a whole window; under ``off`` none of it; a content line
    with no command only inside a case scoped to a project. Held-back
    lines are counted with why.

Dependencies:
    - pytest; motet.core.observability.log_content; motet.core.privacy

Usage:
    pytest tests/unit/core/observability/test_log_content.py -q
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from motet.core.observability.log_content import screen_lines
from motet.core.privacy.access import AccessBasis, Reader
from motet.core.privacy.grants import Grant, GrantKind
from motet.core.tenancy.admin_data_access import AdminDataAccess

NOW = datetime(2026, 10, 24, 12, tzinfo=timezone.utc)
ADMIN = Reader(principal_id="lead", project_id=None, admin=True)
OWNERS = {"cmd-lead": ("lead", "default"), "cmd-ada": ("ada", "default"), "cmd-bob": ("bob", "default")}
LINES: List[Dict[str, Any]] = [
    {"source": "runtime", "line": "command x failed: KeyError (command_failed)", "command_id": "cmd-ada"},
    {"source": "host", "line": "started"},
    {"source": "bundle", "line": "my own print", "command_id": "cmd-lead"},
    {"source": "bundle", "line": "ada's order 4411", "command_id": "cmd-ada"},
    {"source": "mcp", "line": "bob's token refused", "command_id": "cmd-bob"},
    {"source": "workspace", "line": "a background thread", "command_id": None},
]


def _case(**scope: Any) -> Grant:
    return Grant(grant_id="case-1", tenant_id="acme", kind=GrantKind.CASE_ACCESS, holder_id="lead", granted_by="lead",
                 starts_at=NOW - timedelta(hours=1), ends_at=NOW + timedelta(days=7), reason="Ticket 91", **scope)


def _screen(**kw: Any) -> Any:
    args = {"reader": ADMIN, "tenant_id": "acme", "owners": OWNERS, "setting": AdminDataAccess.WITH_REASON,
            "now": NOW, **kw}
    return screen_lines(LINES, **args)


def test_an_admin_sees_metadata_and_their_own_commands_output_and_nothing_else() -> None:
    shown = _screen()
    assert [line["line"] for line in shown.lines] == [
        "command x failed: KeyError (command_failed)", "started", "my own print"]
    assert shown.withheld == 3 and shown.withheld_why == "reason_needed" and shown.reads == []


def test_a_case_covering_a_person_opens_their_output_with_one_row_for_them() -> None:
    shown = _screen(grants=[_case(people=("ada",))])
    assert "ada's order 4411" in [line["line"] for line in shown.lines]
    assert "bob's token refused" not in [line["line"] for line in shown.lines]
    assert [(a.basis, a.grant_id, item.owner_id) for a, item in shown.reads] == [(AccessBasis.CASE, "case-1", "ada")]


def test_a_reason_opens_only_the_one_command_the_read_names() -> None:
    whole_window = _screen(reason="Customer ticket 91")
    assert whole_window.reads == [] and whole_window.withheld == 3
    one = _screen(reason="Customer ticket 91", single_command="cmd-ada")
    assert "ada's order 4411" in [line["line"] for line in one.lines]
    assert [(a.basis, item.item_id) for a, item in one.reads] == [(AccessBasis.REASON, "cmd-ada")]


def test_off_opens_nothing_of_anyone_else_even_with_a_case() -> None:
    shown = _screen(setting=AdminDataAccess.OFF, grants=[_case(people=("ada",))], reason="Customer ticket 91",
                    single_command="cmd-ada")
    assert [line["line"] for line in shown.lines][-1] == "my own print"
    assert shown.withheld == 3 and shown.withheld_why == "admin_access_off"


def test_a_line_with_no_command_is_read_only_inside_a_project_case() -> None:
    assert "a background thread" not in [line["line"] for line in _screen(grants=[_case(people=("ada",))]).lines]
    shown = _screen(grants=[_case(project_id="default")])
    assert "a background thread" in [line["line"] for line in shown.lines]
    assert ("", "seat_log_unattributed") in [(item.owner_id, item.item_id) for _a, item in shown.reads]
