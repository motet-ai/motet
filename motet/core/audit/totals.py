"""
Motet - Command audit totals: fleet-wide model and tool call counts for /metrics

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    Totals of the model calls and tool calls every organization's seats and
    workers made, taken from the command audit record as the platform's
    audit ingest writes it, and served on ``/metrics``. The ingest already
    reads every command's final event; ``fold`` turns a written batch into
    counter increments, and ``add`` writes a pass's increments to one hash
    on the platform Valkey in one round trip. ``metrics_lines`` renders the
    hash as Prometheus counters and histograms. Seats and workers write
    nothing for these totals.

Dependencies:
    - motet.core.audit.events: the model command types and the final statuses
    - motet.core.distributed.tenant_keys: the platform key of the hash
    - structlog: a failed write is logged at warning and never fails the pass

Usage:
    from motet.core.audit import totals

    increments = totals.fold(rows)          # rows: the audit rows a batch wrote
    totals.add(redis, increments)           # once per ingest pass
    text = totals.metrics_lines(redis)      # on /metrics

Notes:
    - Counted: final events of model commands (``MODEL_COMMAND_TYPES``,
      labelled by the provider and model the call resolved) and of
      ``core.tool_execution`` (labelled by ``tool_group``), with status
      ``completed`` or ``failed`` (an error). Cancelled and suspended slices
      are not calls that ended.
    - Labels carry no tenant, task or person: the series count stays the
      number of models in use plus the number of tool groups (core tools by
      name, an MCP server, a bundle, workflows), whatever the number of
      organizations. Per-organization figures are in the audit record.
    - One hash, ``motet:audit:ingest:totals``, field ``<kind>|<label>|<label>|<stat>``.
      The key is in the key inventory's ``motet:audit:ingest:*`` family: the
      platform's Valkey, refused to seats. A key no family covers is refused
      on a hosted stack.
      Counters only grow; a label that stops being used keeps its fields.
    - A batch's increments are added once the ingest has acknowledged its
      entries, so a batch written twice (its acknowledgement failed) counts
      once; a member that stops between its acknowledgement and ``add``
      loses that pass's increments.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import structlog

from motet.core.audit.events import MODEL_COMMAND_TYPES, STATUS_COMPLETED, STATUS_FAILED
from motet.core.distributed.tenant_keys import product_key
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

TOTALS_KEY = product_key("audit:ingest:totals")
TOOL_COMMAND_TYPE = "core.tool_execution"
# Upper bounds in seconds of the duration histograms' buckets (one set for model and tool calls).
BUCKETS: Tuple[float, ...] = (0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0)
_SEP = "|"

_FAMILIES = {
    "model": (("provider", "model"), "motet_model", "Model calls"),
    "tool": (("tool",), "motet_tool", "Tool calls"),
}


def tool_group(tool_name: str) -> str:
    """The label a tool call is counted under: a core tool by name, an MCP server, a bundle, or workflows."""
    name = tool_name.strip()
    if name.startswith("mcp."):
        return ".".join(name.split(".")[:2])
    if name.startswith("workflow_"):
        return "workflow"
    if name.startswith("core."):
        return name
    return name.split(".")[0] or "unknown"


def _label(value: Any) -> str:
    return (str(value or "").strip() or "unknown").replace(_SEP, "_")


def _bucket(seconds: float) -> str:
    for upper in BUCKETS:
        if seconds <= upper:
            return f"b{upper:g}"
    return "binf"


def fold(rows: Iterable[Mapping[str, Any]]) -> Dict[str, int]:
    """A written batch's increments: per label, calls, errors, the summed milliseconds and one duration bucket."""
    out: Counter = Counter()
    for row in rows:
        status = row.get("status")
        if status not in (STATUS_COMPLETED, STATUS_FAILED):
            continue
        command_type = row.get("command_type") or ""
        if command_type in MODEL_COMMAND_TYPES:
            prefix = _SEP.join(("model", _label(row.get("model_provider")), _label(row.get("model_name"))))
        elif command_type == TOOL_COMMAND_TYPE and row.get("tool_name"):
            prefix = _SEP.join(("tool", _label(tool_group(str(row["tool_name"])))))
        else:
            continue
        out[f"{prefix}{_SEP}calls"] += 1
        if status == STATUS_FAILED:
            out[f"{prefix}{_SEP}errors"] += 1
        ms = row.get("duration_ms")
        if isinstance(ms, int) and ms >= 0:
            out[f"{prefix}{_SEP}ms"] += ms
            out[f"{prefix}{_SEP}timed"] += 1
            out[f"{prefix}{_SEP}{_bucket(ms / 1000.0)}"] += 1
    return dict(out)


def add(redis: Any, increments: Mapping[str, int]) -> None:
    """Add a pass's increments to the totals hash in one round trip; a failure is logged and never raises."""
    if not increments:
        return
    try:
        pipe = redis.pipeline(transaction=False)
        for field_name, amount in increments.items():
            pipe.hincrby(TOTALS_KEY, field_name, int(amount))
        pipe.execute()
    except Exception as exc:
        logger.warning("audit_totals_write_failed", fields=len(increments), error=str(exc),
                       error_type=type(exc).__name__)


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _parse(raw: Mapping[Any, Any]) -> Dict[str, Dict[Tuple[str, ...], Dict[str, int]]]:
    """``{kind: {labels: {stat: value}}}`` from the hash's fields; a field of another shape is skipped."""
    parsed: Dict[str, Dict[Tuple[str, ...], Dict[str, int]]] = {kind: {} for kind in _FAMILIES}
    for key, value in raw.items():
        parts = redis_text(key).split(_SEP)
        kind = parts[0]
        if kind not in _FAMILIES or len(parts) != len(_FAMILIES[kind][0]) + 2:
            continue
        try:
            amount = int(redis_text(value))
        except ValueError:
            continue
        parsed[kind].setdefault(tuple(parts[1:-1]), {})[parts[-1]] = amount
    return parsed


def metrics_lines(redis: Any) -> str:
    """The totals as Prometheus text: ``motet_<kind>_calls_total``, ``…_call_errors_total``, ``…_call_duration_seconds``."""
    parsed = _parse(redis.hgetall(TOTALS_KEY) or {})
    lines: List[str] = []
    for kind, (names, prefix, what) in _FAMILIES.items():
        total, errors, family = f"{prefix}_calls_total", f"{prefix}_call_errors_total", f"{prefix}_call_duration_seconds"
        # Each family's samples follow its own HELP and TYPE lines, as the exposition format requires.
        calls: List[str] = [f"# HELP {total} {what} that ended, from the command audit record.",
                            f"# TYPE {total} counter"]
        failed: List[str] = [f"# HELP {errors} {what} that failed, from the command audit record.",
                             f"# TYPE {errors} counter"]
        took: List[str] = [f"# HELP {family} How long {what.lower()} took, from the command audit record.",
                           f"# TYPE {family} histogram"]
        for labels, stats in sorted(parsed[kind].items()):
            base = ",".join(f'{name}="{_escape(value)}"' for name, value in zip(names, labels))
            calls.append(f"{total}{{{base}}} {stats.get('calls', 0)}")
            failed.append(f"{errors}{{{base}}} {stats.get('errors', 0)}")
            running = 0
            for upper in BUCKETS:
                running += stats.get(f"b{upper:g}", 0)
                took.append(f'{family}_bucket{{{base},le="{upper:g}"}} {running}')
            timed = stats.get("timed", 0)
            took.append(f'{family}_bucket{{{base},le="+Inf"}} {timed}')
            took.append(f"{family}_sum{{{base}}} {stats.get('ms', 0) / 1000.0}")
            took.append(f"{family}_count{{{base}}} {timed}")
        lines += calls + failed + took
    return "\n".join(lines) + "\n"


def merge(into: Dict[str, int], more: Optional[Mapping[str, int]]) -> Dict[str, int]:
    """Add ``more``'s increments to ``into`` (in place) and return it."""
    for field_name, amount in (more or {}).items():
        into[field_name] = into.get(field_name, 0) + amount
    return into


__all__ = ["BUCKETS", "TOTALS_KEY", "add", "fold", "merge", "metrics_lines", "tool_group"]
