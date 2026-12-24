"""
Motet - Command audit health: how an organization's agents and runs are doing

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    The audit record's answers to an organization admin's "is it working
    for people?", in their terms (Manage's Home and Agents):

    - ``agent_stats``: per agent, its turns in a window, how many failed
      and the median reply time (a turn's first event to its last finish,
      so a turn that waited for an approval counts its wait).
    - ``run_summary``: the organization's runs in a window, how many failed
      and why, plus how often an agent could not start. A run is a task
      started by people's work: an agent turn or its resume, a workflow, a
      direct tool call, an event handler, a file being indexed, or a
      bundle's command. Platform plumbing (seat wakes, releases, memory
      upkeep, reads) is not a run; a failed seat wake is counted as
      ``start_failures`` instead.
    - A failed run's cause comes from what failed first in it (the first
      command to finish failed, so a tool's failure is not hidden by the
      turn that failed after it), not from
      ``error_class`` (mostly a generic ``Error`` or an exception name):
      ``agents`` (a turn, a resume, a model call or a seat wake), ``tools``
      (a tool call, an MCP or bundle tool, a bundle command), ``files``
      (file reading and indexing), ``handlers`` (an event handler run) or
      ``other``.

    Reads go through ``reader.scoped_cursor``, so row-level security holds
    the organization's scope. Metadata only: no command data or result,
    and nothing about seats or hosts.

Dependencies:
    - motet.core.audit.reader: the scoped cursor and the read URL
    - psycopg: the queries (``sql`` composition)

Usage:
    from motet.core.audit.health import agent_stats, organization_health, run_summary

    since = datetime.now(timezone.utc) - timedelta(hours=24)
    agents = agent_stats("acme", since, admin=False)
    runs = run_summary("acme", since, admin=False)   # {"total", "failed", "by_cause", "start_failures", ...}
    agents, runs = organization_health("acme", since, admin=False)   # both, one connection

Notes:
    - ``admin`` is the platform admin's read (``motet_audit_admin``) of the
      named organization; anyone else reads under ``motet_audit_reader``
      with the organization set.
    - The group-by output is small (a row per root type, status and first
      failure), so the causes are decided here, where they are tested.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from motet.core.audit.reader import ROOT_PREDICATE, read_url, scoped_cursor, table_identifier

AGENT_TURN = "core.agent_turn"
#: Core commands that start a run of people's work. Any bundle command does too.
WORK_ROOTS = frozenset({
    "core.agent_turn", "core.resume_agent_turn", "core.resume_subagent", "core.background_call",
    "core.workflow_execution",
    "core.resume_workflow", "core.tool_execution", "core.event_handler_invoke", "core.prepare_artifact_index",
})
#: A seat wake: its failure means an agent (or its tools) could not start.
WAKE_PREFIX = "core.ensure_"

CAUSE_AGENTS = "agents"
CAUSE_TOOLS = "tools"
CAUSE_FILES = "files"
CAUSE_HANDLERS = "handlers"
CAUSE_OTHER = "other"
CAUSES = (CAUSE_AGENTS, CAUSE_TOOLS, CAUSE_FILES, CAUSE_HANDLERS, CAUSE_OTHER)

_AGENT_TYPES = frozenset({"core.agent_turn", "core.resume_agent_turn", "core.resume_subagent", "core.spawn_agents"})
_FILE_TYPES = frozenset({"core.prepare_artifact_index", "core.ocr_image_page", "core.ocr_embedded_image"})


def is_work_root(command_type: Optional[str]) -> bool:
    """Whether a task started by ``command_type`` is people's work (a run), not platform plumbing."""
    kind = str(command_type or "")
    if kind in WORK_ROOTS:
        return True
    # A bundle's command; recorded actions (approval.*, tool_policy.*, api.*) never reach here.
    return "." in kind and not kind.startswith("core.")


def cause_of(failed_type: Optional[str], failed_tool: Optional[str], root_type: Optional[str]) -> str:
    """Why a failed run failed, from the first command that failed in it (else its root)."""
    if root_type == "core.event_handler_invoke":
        return CAUSE_HANDLERS
    kind = str(failed_type or root_type or "")
    if kind in _AGENT_TYPES or kind.startswith(WAKE_PREFIX) or kind.startswith("core.model_"):
        return CAUSE_AGENTS
    if kind in _FILE_TYPES or kind.startswith("core.ocr_"):
        return CAUSE_FILES
    if failed_tool or kind in ("core.tool_execution", "core.tool_call") or kind.startswith("core.mcp"):
        return CAUSE_TOOLS
    if "." in kind and not kind.startswith("core."):
        return CAUSE_TOOLS  # a bundle's command or tool
    return CAUSE_OTHER


def build_agent_query(tenant_id: str, since: datetime) -> tuple:
    """Per agent: turns, failed turns, median reply seconds of the completed ones, in the window."""
    from psycopg import sql

    query = sql.SQL(
        "SELECT agent_id, count(*), count(*) FILTER (WHERE status = 'failed'), "
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY reply) FILTER (WHERE status = 'completed') "
        "FROM (SELECT command_id, max(agent_id) AS agent_id, "
        "(array_agg(status ORDER BY created_at DESC))[1] AS status, "
        "extract(epoch FROM max(finished_at) - min(created_at)) AS reply "
        "FROM {table} WHERE tenant_id = %(tenant_id)s AND created_at >= %(since)s AND command_type = %(turn)s "
        "AND COALESCE(agent_id, '') <> '' GROUP BY command_id) turns "
        "GROUP BY agent_id ORDER BY count(*) DESC, agent_id"
    ).format(table=table_identifier())
    return query, {"tenant_id": tenant_id, "since": since, "turn": AGENT_TURN}


def build_run_query(tenant_id: str, since: datetime) -> tuple:
    """Per (root type, root status, first failed type, its tool): how many tasks, in the window."""
    from psycopg import sql

    root = sql.SQL(ROOT_PREDICATE)
    # What failed first is what finished failed first: a turn ends failed after the tool inside it.
    ended = sql.SQL("COALESCE(finished_at, created_at)")
    query = sql.SQL(
        "SELECT root_type, root_status, failed_type, failed_tool, count(*) FROM ("
        "SELECT task_id, "
        "(array_agg(command_type ORDER BY created_at) FILTER (WHERE {root}))[1] AS root_type, "
        "(array_agg(status ORDER BY created_at DESC) FILTER (WHERE {root}))[1] AS root_status, "
        "(array_agg(command_type ORDER BY {ended}) FILTER (WHERE status = 'failed'))[1] AS failed_type, "
        "(array_agg(COALESCE(tool_name, '') ORDER BY {ended}) FILTER (WHERE status = 'failed'))[1] "
        "AS failed_tool "
        "FROM {table} WHERE tenant_id = %(tenant_id)s AND created_at >= %(since)s "
        "AND COALESCE(task_id, '') <> '' AND 'execute' = ANY(recorded_by) "
        "GROUP BY task_id) tasks GROUP BY 1, 2, 3, 4"
    ).format(root=root, ended=ended, table=table_identifier())
    return query, {"tenant_id": tenant_id, "since": since}


def build_wake_query(tenant_id: str, since: datetime) -> tuple:
    """Seat wakes in the window and how many of them ended failed."""
    from psycopg import sql

    query = sql.SQL(
        "SELECT count(*), count(*) FILTER (WHERE status = 'failed') FROM ("
        "SELECT command_id, (array_agg(status ORDER BY created_at DESC))[1] AS status "
        "FROM {table} WHERE tenant_id = %(tenant_id)s AND created_at >= %(since)s "
        "AND command_type LIKE %(wake)s GROUP BY command_id) wakes"
    ).format(table=table_identifier())
    return query, {"tenant_id": tenant_id, "since": since, "wake": WAKE_PREFIX + "%"}


def _agents_from(rows: List[tuple]) -> List[Dict[str, Any]]:
    return [{"agent_id": agent, "turns": int(turns), "failed": int(failed),
             "median_reply_seconds": round(float(median), 2) if median is not None else None}
            for agent, turns, failed, median in rows]


def _read_agents(cur: Any, tenant_id: str, since: datetime) -> List[Dict[str, Any]]:
    query, params = build_agent_query(tenant_id, since)
    cur.execute(query, params)
    return _agents_from(cur.fetchall())


def _read_runs(cur: Any, tenant_id: str, since: datetime) -> Dict[str, Any]:
    run_query, run_params = build_run_query(tenant_id, since)
    cur.execute(run_query, run_params)
    rows = cur.fetchall()
    wake_query, wake_params = build_wake_query(tenant_id, since)
    cur.execute(wake_query, wake_params)
    wakes = cur.fetchall()
    return fold_runs(rows, wakes[0] if wakes else (0, 0))


def agent_stats(tenant_id: str, since: datetime, *, admin: bool, connect: Optional[Callable[..., Any]] = None,
                url: str = "", switch_role: bool = True) -> List[Dict[str, Any]]:
    """Each agent's turns since ``since``: ``agent_id``, ``turns``, ``failed``, ``median_reply_seconds``."""
    url = read_url(tenant_id, admin=admin, url=url)
    with scoped_cursor(url, tenant_id, admin=admin, switch_role=switch_role, connect=connect) as cur:
        return _read_agents(cur, tenant_id, since)


def fold_runs(rows: List[tuple], wakes: tuple) -> Dict[str, Any]:
    """The run summary from the run query's rows and the wake query's (total, failed)."""
    by_cause = {cause: 0 for cause in CAUSES}
    total = failed = 0
    for root_type, root_status, failed_type, failed_tool, count in rows:
        if not is_work_root(root_type):
            continue
        total += int(count)
        if root_status == "failed":
            failed += int(count)
            by_cause[cause_of(failed_type, failed_tool, root_type)] += int(count)
    wake_total, wake_failed = (int(wakes[0] or 0), int(wakes[1] or 0)) if wakes else (0, 0)
    return {"total": total, "failed": failed, "by_cause": by_cause,
            "starts": wake_total, "start_failures": wake_failed}


def run_summary(tenant_id: str, since: datetime, *, admin: bool, connect: Optional[Callable[..., Any]] = None,
                url: str = "", switch_role: bool = True) -> Dict[str, Any]:
    """The organization's runs since ``since``: totals, failures by cause, and seat starts that failed."""
    url = read_url(tenant_id, admin=admin, url=url)
    with scoped_cursor(url, tenant_id, admin=admin, switch_role=switch_role, connect=connect) as cur:
        return _read_runs(cur, tenant_id, since)


def organization_health(tenant_id: str, since: datetime, *, admin: bool,
                        connect: Optional[Callable[..., Any]] = None, url: str = "",
                        switch_role: bool = True) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """``agent_stats`` and ``run_summary`` together: one connection, one transaction."""
    url = read_url(tenant_id, admin=admin, url=url)
    with scoped_cursor(url, tenant_id, admin=admin, switch_role=switch_role, connect=connect) as cur:
        return _read_agents(cur, tenant_id, since), _read_runs(cur, tenant_id, since)


__all__ = [
    "AGENT_TURN", "CAUSES", "CAUSE_AGENTS", "CAUSE_FILES", "CAUSE_HANDLERS", "CAUSE_OTHER", "CAUSE_TOOLS",
    "WORK_ROOTS", "agent_stats", "build_agent_query", "build_run_query", "build_wake_query", "cause_of",
    "fold_runs", "is_work_root", "organization_health", "run_summary",
]
