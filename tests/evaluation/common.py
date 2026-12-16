"""
Motet - Evaluation report helpers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-11

Description:
    Helpers shared by the evaluations under ``tests/evaluation/``: the run's
    identity (commit and date), percentiles, reading and writing a JSON
    report, comparing a report with the committed baseline (cases that
    started or stopped passing, metric deltas) and rendering markdown tables.
    An evaluation's report is a dict with ``date``, ``commit``, ``metrics``
    (name to number) and ``cases`` (id to a dict with at least ``passed``).

Dependencies:
    - json / subprocess / datetime (stdlib): report files, the commit, the date

Usage:
    from tests.evaluation.common import (
        compare_to_baseline, markdown_table, percentile, run_identity,
    )

    report = {**run_identity(), "metrics": {"recall_at_3": 0.8}, "cases": {...}}
    diff = compare_to_baseline(report, baseline)
    print(markdown_table(["metric", "value"], [["recall_at_3", "0.80"]]))

Notes:
    - The commit comes from ``MOTET_EVAL_COMMIT`` when set. Inside the Docker
      test runner mounted from a git worktree, git cannot read the repository
      (the worktree's ``.git`` points outside the mount), so pass the commit
      from the host: ``-e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD)``.
    - Percentiles use linear interpolation between closest ranks.
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence


def percentile(values: Iterable[float], pct: float) -> Optional[float]:
    """The ``pct`` percentile (0-100) of ``values``; None when empty."""
    data = sorted(float(v) for v in values)
    if not data:
        return None
    if len(data) == 1:
        return data[0]
    rank = (len(data) - 1) * (pct / 100.0)
    low, high = math.floor(rank), math.ceil(rank)
    if low == high:
        return data[low]
    return data[low] + (data[high] - data[low]) * (rank - low)


def git_commit() -> str:
    """The commit under test: ``MOTET_EVAL_COMMIT``, else ``git rev-parse``, else ``unknown``."""
    explicit = os.environ.get("MOTET_EVAL_COMMIT", "").strip()
    if explicit:
        return explicit
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=10,
            cwd=Path(__file__).resolve().parent,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else "unknown"


def run_identity() -> Dict[str, str]:
    """``date`` (UTC, ISO 8601 day) and ``commit`` for a report."""
    return {"date": _dt.datetime.now(_dt.timezone.utc).date().isoformat(), "commit": git_commit()}


def write_report(path: Path, report: Dict[str, Any]) -> None:
    """Write a report as stable, readable JSON (sorted keys, two-space indent)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")


def load_report(path: Path) -> Optional[Dict[str, Any]]:
    """A report from disk, or None when the file does not exist."""
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def compare_to_baseline(current: Dict[str, Any], baseline: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """What changed since the baseline.

    Returns ``regressions`` (cases passing in the baseline, failing now),
    ``fixed`` (failing then, passing now), ``new`` (no baseline entry) and
    ``metrics`` (name to ``{"baseline", "current", "delta"}`` for numbers in
    both reports).
    """
    if not baseline:
        return {"regressions": [], "fixed": [], "new": sorted(current.get("cases", {})), "metrics": {}}
    then = baseline.get("cases", {})
    now = current.get("cases", {})
    regressions = sorted(c for c, r in now.items() if c in then and then[c].get("passed") and not r.get("passed"))
    fixed = sorted(c for c, r in now.items() if c in then and not then[c].get("passed") and r.get("passed"))
    new = sorted(c for c in now if c not in then)
    metrics: Dict[str, Dict[str, Optional[float]]] = {}
    for name, value in (current.get("metrics") or {}).items():
        old = (baseline.get("metrics") or {}).get(name)
        if isinstance(value, (int, float)) and isinstance(old, (int, float)):
            metrics[name] = {"baseline": old, "current": value, "delta": value - old}
    return {"regressions": regressions, "fixed": fixed, "new": new, "metrics": metrics}


def markdown_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """A GitHub markdown table."""
    lines = ["| " + " | ".join(str(h) for h in headers) + " |",
             "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def fmt(value: Any, digits: int = 2) -> str:
    """A number for a table; ``-`` for None."""
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def diff_lines(diff: Dict[str, Any]) -> List[str]:
    """Plain-text lines describing ``compare_to_baseline``'s result."""
    lines = []
    if diff["regressions"]:
        lines.append("REGRESSIONS (passed in the baseline, fail now): " + ", ".join(diff["regressions"]))
    if diff["fixed"]:
        lines.append("Now passing (failed in the baseline): " + ", ".join(diff["fixed"]))
    if diff["new"]:
        lines.append("Not in the baseline: " + ", ".join(diff["new"]))
    if not lines:
        lines.append("Same pass/fail as the baseline.")
    return lines


__all__ = [
    "compare_to_baseline",
    "diff_lines",
    "fmt",
    "git_commit",
    "load_report",
    "markdown_table",
    "percentile",
    "run_identity",
    "write_report",
]
