"""
Motet - Audit health rules

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    What counts as a run (people's work, not platform plumbing or recorded
    actions), which cause a failed run gets from what failed first in it,
    how the run query's rows fold into the summary, and that both reads
    run under the reader role scoped to the organization. The SQL itself
    runs against Postgres in tests/integration/test_audit_health_postgres.py.

Dependencies:
    - motet.core.audit.health

Usage:
    pytest tests/unit/audit/test_audit_health.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, List

import pytest

from motet.core.audit import health


@pytest.mark.parametrize("command_type, work", [
    ("core.agent_turn", True), ("core.resume_agent_turn", True), ("core.workflow_execution", True),
    ("core.tool_execution", True), ("core.event_handler_invoke", True), ("core.prepare_artifact_index", True),
    ("hosted-demo.format_table", True),
    ("core.ensure_tenant_seat", False), ("core.release_mcp_server_seat", False), ("core.memory_summarize", False),
    ("core.conversation_get", False), ("core.tool_list", False), ("", False), (None, False),
])
def test_a_run_is_peoples_work(command_type: Any, work: bool) -> None:
    assert health.is_work_root(command_type) is work


@pytest.mark.parametrize("failed_type, tool, root, cause", [
    ("core.agent_turn", "", "core.agent_turn", "agents"),
    ("core.ensure_tenant_seat", "", "core.agent_turn", "agents"),
    ("core.model_stream", "", "core.agent_turn", "agents"),
    ("core.tool_execution", "mcp.github.create_issue", "core.agent_turn", "tools"),
    ("core.mcp_call", "", "core.agent_turn", "tools"),
    ("hosted-demo.format_table", "", "core.agent_turn", "tools"),
    ("core.prepare_artifact_index", "", "core.prepare_artifact_index", "files"),
    ("core.ocr_image_page", "", "core.prepare_artifact_index", "files"),
    ("core.tool_execution", "core.web_search", "core.event_handler_invoke", "handlers"),
    (None, None, "core.workflow_execution", "other"),
    (None, None, "core.agent_turn", "agents"),
])
def test_a_failed_run_gets_the_cause_of_what_failed_first(failed_type: Any, tool: Any, root: str, cause: str) -> None:
    assert health.cause_of(failed_type, tool, root) == cause


def test_the_summary_counts_runs_and_their_causes_and_leaves_plumbing_out() -> None:
    rows = [
        ("core.agent_turn", "completed", None, None, 10),
        ("core.agent_turn", "failed", "core.tool_execution", "mcp.github.x", 2),
        ("core.agent_turn", "failed", "core.agent_turn", "", 1),
        ("core.agent_turn", "completed", "core.tool_execution", "mcp.github.x", 3),  # recovered: not failed
        ("core.ensure_tenant_seat", "failed", "core.ensure_tenant_seat", "", 4),     # plumbing
    ]  # recorded actions (tool_policy.*, approval.*) never get here: the query reads executed rows only
    assert health.fold_runs(rows, (9, 1)) == {
        "total": 16, "failed": 3,
        "by_cause": {"agents": 1, "tools": 2, "files": 0, "handlers": 0, "other": 0},
        "starts": 9, "start_failures": 1,
    }


class _Conn:
    def __init__(self, results: List[List[tuple]]) -> None:
        self.results, self.statements = list(results), []

    def __enter__(self) -> "_Conn":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def transaction(self) -> "_Conn":
        return self

    def cursor(self) -> "_Conn":
        return self

    def execute(self, statement: Any, params: Any = None) -> None:
        self.statements.append((statement, params))

    def fetchall(self) -> List[tuple]:
        return self.results.pop(0)


SINCE = datetime(2026, 10, 27, tzinfo=timezone.utc)


def test_agent_stats_read_under_the_reader_role_for_the_organization() -> None:
    conn = _Conn([[("core.default", 4, 1, 4.0), ("sales.bot", 1, 0, None)]])
    stats = health.agent_stats("acme", SINCE, admin=False, connect=lambda *a, **k: conn, url="postgresql://x")
    assert conn.statements[0][0] == "SET LOCAL ROLE motet_audit_reader"
    assert conn.statements[1][1] == ("acme",)
    assert conn.statements[2][1] == {"tenant_id": "acme", "since": SINCE, "turn": "core.agent_turn"}
    assert stats == [{"agent_id": "core.default", "turns": 4, "failed": 1, "median_reply_seconds": 4.0},
                     {"agent_id": "sales.bot", "turns": 1, "failed": 0, "median_reply_seconds": None}]


def test_run_summary_reads_runs_then_starts_in_one_transaction() -> None:
    conn = _Conn([[("core.agent_turn", "failed", "core.agent_turn", "", 2)], [(5, 1)]])
    summary = health.run_summary("acme", SINCE, admin=False, connect=lambda *a, **k: conn, url="postgresql://x")
    assert (summary["total"], summary["failed"], summary["starts"], summary["start_failures"]) == (2, 2, 5, 1)
    assert conn.statements[3][1] == {"tenant_id": "acme", "since": SINCE, "wake": "core.ensure_%"}


def test_a_read_without_an_organization_is_refused() -> None:
    with pytest.raises(ValueError):
        health.run_summary("", SINCE, admin=False, url="postgresql://x")


def test_the_summary_reads_agents_and_runs_over_one_connection() -> None:
    conn = _Conn([[("core.default", 2, 0, 3.0)], [("core.agent_turn", "completed", None, None, 2)], [(1, 0)]])
    opened: List[Any] = []
    agents, runs = health.organization_health(
        "acme", SINCE, admin=False, connect=lambda *a, **k: opened.append(1) or conn, url="postgresql://x")
    assert len(opened) == 1
    assert agents[0]["turns"] == 2 and (runs["total"], runs["starts"]) == (2, 1)
