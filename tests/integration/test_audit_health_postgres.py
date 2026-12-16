"""
Motet - Audit health queries on real Postgres

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-27

Description:
    ``motet.core.audit.health`` against the real audit table: rows written
    the way the ingest writes them (``row_from_event`` + ``write_rows``),
    read back under the reader role scoped to the organization. Agent
    stats count each turn once whatever its slices, with failures and the
    median reply; the run summary counts runs started by people's work
    (not seat wakes, reads or recorded actions), gives each failed run the
    cause of what failed first in it, and counts failed seat starts; and
    another organization's rows never show.

Dependencies:
    - Postgres at MOTET_POSTGRES_URL (the Docker test stack, tests/docker-compose.test.yml)
    - motet.core.audit: migrate, store, health

Usage:
    docker-compose -f tests/docker-compose.test.yml run --rm test-runner \\
        python -m pytest tests/integration/test_audit_health_postgres.py -q

Notes:
    - Each test uses its own organization id; rows from earlier runs stay.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, List

import pytest

pytestmark = [pytest.mark.integration]

PG = os.environ.get("MOTET_POSTGRES_URL", "")
if not PG:
    pytest.skip("MOTET_POSTGRES_URL is not set (run in the Docker test stack)", allow_module_level=True)

psycopg = pytest.importorskip("psycopg")


@pytest.fixture(scope="module", autouse=True)
def _schema() -> None:
    from motet.core.audit.migrate import upgrade

    upgrade(PG)


NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _event(tenant: str, command_id: str, command_type: str, event: str, *, task: str, at: datetime,
           parent: str = "", agent: str = "", tool: str = "", created: datetime = NOW,
           side: str = "execute") -> dict:
    return {"created_at": created.isoformat(), "command_id": command_id, "command_type": command_type,
            "tenant_id": tenant, "task_id": task, "parent_command_id": parent, "root_command_id": "",
            "agent_id": agent, "tool_name": tool, "event": event, "at": str(at.timestamp()), "side": side}


def _write(events: List[dict]) -> None:
    from motet.core.audit.store import row_from_event, write_rows

    rows = [row_from_event(e) for e in events]
    with psycopg.connect(PG, autocommit=True) as conn:
        write_rows(conn, [r for r in rows if r])


def _turn(tenant: str, *, agent: str, status: str, seconds: float, created: datetime = NOW,
          tool_failed: bool = False) -> List[dict]:
    task, turn = uuid.uuid4().hex, uuid.uuid4().hex
    events = [_event(tenant, turn, "core.agent_turn", "started", task=task, agent=agent, at=created, created=created)]
    if tool_failed:
        tool = uuid.uuid4().hex
        events.append(_event(tenant, tool, "core.tool_execution", "failed", task=task, parent=turn, tool="mcp.github.x",
                             at=created + timedelta(seconds=1), created=created + timedelta(seconds=1)))
    events.append(_event(tenant, turn, "core.agent_turn", status, task=task, agent=agent,
                         at=created + timedelta(seconds=seconds), created=created))
    return events


def _single(tenant: str, command_type: str, status: str, *, side: str = "execute") -> List[dict]:
    command = uuid.uuid4().hex
    return [_event(tenant, command, command_type, status, task=command, at=NOW, side=side)]


def test_agent_stats_count_each_turn_once_with_failures_and_the_median_reply() -> None:
    from motet.core.audit.health import agent_stats

    acme, other = f"health-{uuid.uuid4().hex[:8]}", f"health-{uuid.uuid4().hex[:8]}"
    events: List[Any] = []
    for seconds in (2, 4, 6):
        events += _turn(acme, agent="core.default", status="completed", seconds=seconds)
    events += _turn(acme, agent="core.default", status="failed", seconds=1)
    events += _turn(acme, agent="sales.assistant", status="completed", seconds=3)
    events += _turn(other, agent="core.default", status="failed", seconds=1)
    events += _turn(acme, agent="core.default", status="completed", seconds=9, created=NOW - timedelta(days=2))
    _write(events)
    stats = agent_stats(acme, NOW - timedelta(hours=24), admin=False, url=PG)
    assert stats == [
        {"agent_id": "core.default", "turns": 4, "failed": 1, "median_reply_seconds": 4.0},
        {"agent_id": "sales.assistant", "turns": 1, "failed": 0, "median_reply_seconds": 3.0},
    ]


def test_the_run_summary_counts_peoples_work_and_gives_each_failure_its_cause() -> None:
    from motet.core.audit.health import run_summary

    acme = f"health-{uuid.uuid4().hex[:8]}"
    events: List[Any] = []
    events += _turn(acme, agent="core.default", status="completed", seconds=2)
    events += _turn(acme, agent="core.default", status="failed", seconds=2, tool_failed=True)  # a tool failed
    events += _turn(acme, agent="core.default", status="failed", seconds=2)                    # the turn itself
    events += _single(acme, "core.prepare_artifact_index", "failed")
    events += _single(acme, "core.event_handler_invoke", "failed")
    events += _single(acme, "hosted-demo.format_table", "completed")
    events += _single(acme, "core.ensure_tenant_seat", "failed")      # plumbing: a failed start, not a run
    events += _single(acme, "core.ensure_tenant_seat", "completed")
    events += _single(acme, "core.conversation_get", "failed")        # a read: not a run
    events += _single(acme, "tool_policy.rule_added", "completed", side="api")  # a recorded action
    _write(events)
    summary = run_summary(acme, NOW - timedelta(hours=24), admin=False, url=PG)
    assert (summary["total"], summary["failed"]) == (6, 4)
    assert summary["by_cause"] == {"agents": 1, "tools": 1, "files": 1, "handlers": 1, "other": 0}
    assert (summary["starts"], summary["start_failures"]) == (2, 1)
