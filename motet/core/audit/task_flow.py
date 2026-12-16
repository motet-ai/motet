"""
Motet - Task flow from the audit record

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Builds one task's flow from its audit rows (``reader.task_commands``).
    A resumable command has a row per slice (each resume is dispatched with
    its own ``created_at``, which keys the row), so ``merge_slices`` first
    folds a command's rows into one: its first slice's creation, the
    latest slice's status, worker and error, the earliest start and latest
    finish, the slices' summed execution time and its highest resume
    epoch. Then the graph of which command dispatched which (nodes and edges from
    ``parent_command_id``) and a summary (how long the task took, counts by
    status, worker and command type, the slowest step, the share that
    completed). Every input is metadata the audit record holds; no command
    data or result is read, so the flow is safe to show any admin who may
    read the task's rows.

Dependencies:
    - motet.core.audit.reader: the rows (``COLUMNS``)

Usage:
    from motet.core.audit.reader import task_commands
    from motet.core.audit.task_flow import flow_graph, flow_summary, merge_slices

    rows, truncated = task_commands("acme", task_id, admin=False)
    commands = merge_slices(rows)
    graph, summary = flow_graph(commands), flow_summary(commands)

Notes:
    - An edge names its parent and child as ``source`` and ``target``; a
      parent outside the rows (another task's, or past the read cap) is
      left as a dangling edge the view draws as a root.
    - The task's duration is wall time, from its first command's creation
      to its last finish, not the sum of its steps.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any, Dict, List, Optional

STATUS_COMPLETED = "completed"


def _latest(rows: List[Dict[str, Any]], field: str) -> Any:
    """The newest slice's non-empty ``field`` (rows oldest first)."""
    return next((row[field] for row in reversed(rows) if row.get(field) not in (None, "")), None)


def merge_slices(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One row per command, oldest first, its slices' rows folded together."""
    by_command: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        by_command.setdefault(row["command_id"], []).append(row)
    merged: List[Dict[str, Any]] = []
    for slices in by_command.values():
        slices.sort(key=lambda row: row["created_at"])
        if len(slices) == 1:
            merged.append(slices[0])
            continue
        command = dict(slices[0])
        for field in ("status", "worker_id", "error_class", "loop_iteration", "tool_name", "workflow_id",
                      "model_provider", "model_name", "agent_id", "parent_command_id", "root_command_id"):
            command[field] = _latest(slices, field)
        starts = [row["started_at"] for row in slices if row.get("started_at")]
        finishes = [row["finished_at"] for row in slices if row.get("finished_at")]
        command["started_at"] = min(starts) if starts else None
        command["finished_at"] = max(finishes) if finishes else None
        durations = [row["duration_ms"] for row in slices if row.get("duration_ms") is not None]
        command["duration_ms"] = sum(durations) if durations else None
        epochs = [row["resume_epoch"] for row in slices if row.get("resume_epoch") is not None]
        command["resume_epoch"] = max(epochs) if epochs else None
        command["recorded_by"] = sorted({side for row in slices for side in (row.get("recorded_by") or [])})
        merged.append(command)
    merged.sort(key=lambda row: row["created_at"])
    return merged


def flow_graph(rows: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Nodes (one per command) and edges (parent to child) for a task's rows."""
    nodes = [{
        "id": row["command_id"], "type": row.get("command_type") or "unknown", "status": row.get("status") or "",
        "worker_id": row.get("worker_id"), "duration_ms": row.get("duration_ms"), "created_at": row.get("created_at"),
    } for row in rows]
    edges = [{"source": row["parent_command_id"], "target": row["command_id"], "type": "triggers"}
             for row in rows if row.get("parent_command_id")]
    return {"nodes": nodes, "edges": edges}


def _ends(row: Dict[str, Any]) -> Optional[datetime]:
    value = row.get("finished_at") or row.get("started_at") or row.get("created_at")
    return value if isinstance(value, datetime) else None


def flow_summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """How the task went: wall time, counts by status, worker and type, its slowest step, the share completed."""
    if not rows:
        return {"total_commands": 0}
    created = [row["created_at"] for row in rows if isinstance(row.get("created_at"), datetime)]
    ends = [end for end in (_ends(row) for row in rows) if end is not None]
    timed = [row for row in rows if row.get("duration_ms") is not None]
    slowest = max(timed, key=lambda row: row["duration_ms"]) if timed else None
    return {
        "total_commands": len(rows),
        "total_duration_ms": int((max(ends) - min(created)).total_seconds() * 1000) if created and ends else None,
        "status_breakdown": dict(Counter(row.get("status") or "unknown" for row in rows)),
        "worker_breakdown": dict(Counter(row.get("worker_id") or "unknown" for row in rows)),
        "command_type_breakdown": dict(Counter(row.get("command_type") or "unknown" for row in rows)),
        "slowest_command": {
            "command_id": slowest["command_id"], "command_type": slowest.get("command_type"),
            "duration_ms": slowest["duration_ms"],
        } if slowest else None,
        "success_rate": sum(1 for row in rows if row.get("status") == STATUS_COMPLETED) / len(rows),
    }


__all__ = ["flow_graph", "flow_summary", "merge_slices"]
