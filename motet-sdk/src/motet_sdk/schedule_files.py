"""
Motet SDK - Schedules an App Bundle Declares

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    An ``app`` bundle declares each of its fixed schedules in
    ``schedules/<name>.yaml``; installing the bundle creates them, owned by
    it, and an upgrade or an uninstall reconciles them by name. This module
    reads those files and holds them to their shape, the one copy of the
    rules the platform's lint, ``motet bundle check`` and the local
    runtime share:

    .. code-block:: yaml

        name: weekly-pipeline-report      # the file's own name
        description: Monday summary of open deals
        target: core.agent_turn           # a core command, or a command of a depends_on bundle
        data: {agent_id: sales.assistant, message: "Summarise last week's pipeline changes."}
        when:
          cron: "0 9 * * MON"             # or interval_seconds
          timezone: America/New_York      # optional; UTC when absent
          until: "2027-12-31"             # optional
          max_runs: 52                    # optional
        run_as: sales/reporter            # one of the manifest's run_as entries
        enabled: true                     # false installs it paused

    Only recurring schedules: a one-time schedule belongs to code
    (``motet.schedules.create``).

Dependencies:
    - PyYAML: the files
    - zoneinfo: whether a time zone is an IANA name

Usage:
    from motet_sdk.schedule_files import read_declared_schedules

    schedules, problems = read_declared_schedules(files)   # [{"name": ..., "target": ..., ...}], ["..."]

Notes:
    - ``cadence_problem`` is the platform's rule for every schedule's
      timing, a declared one or not: at most once a minute (an interval of
      at least 60 s, a cron expression of five fields).
    - The platform checks what this cannot: the cron expression, the target
      against the bundle's permissions, ``data`` against the target's
      schema, and ``run_as`` against the manifest.
    - ``until`` is a date or an ISO 8601 time; a date, or a time with no
      offset, is read in UTC.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

SCHEDULE_DIR = "schedules/"
SCHEDULE_KEYS = frozenset({"name", "description", "target", "data", "when", "run_as", "enabled"})
WHEN_KEYS = frozenset({"cron", "interval_seconds", "timezone", "until", "max_runs"})
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
#: Every recurring schedule, whoever makes it, fires at most once a minute: an interval of at least this many
#: seconds, or a cron expression of ``CRON_FIELDS`` fields (minute resolution; a seconds field is refused).
MIN_INTERVAL_SECONDS = 60
CRON_FIELDS = 5


def cadence_problem(cron: Any, interval: Any) -> str:
    """Why a recurring schedule's timing would fire more often than once a minute, or is not a timing ("" when it
    fires at most once a minute). The one rule the platform holds every schedule to, and this lint too."""
    if cron is not None and (not isinstance(cron, str) or len(cron.split()) != CRON_FIELDS):
        return (f"a cron expression has {CRON_FIELDS} fields (minute, hour, day of month, month, day of week), "
                "such as \"0 9 * * MON\": a schedule fires at most once a minute")
    if interval is not None and (not isinstance(interval, int) or isinstance(interval, bool)
                                 or interval < MIN_INTERVAL_SECONDS):
        return (f"interval_seconds is a whole number of seconds, at least {MIN_INTERVAL_SECONDS}: a schedule "
                "fires at most once a minute")
    return ""


def schedule_paths(files: Dict[str, Any]) -> List[str]:
    """The bundle's schedule files: ``schedules/<name>.yaml`` (or ``.yml``), one level deep."""
    return sorted(p for p in files if p.startswith(SCHEDULE_DIR) and p.endswith((".yaml", ".yml"))
                  and "/" not in p[len(SCHEDULE_DIR):])


def _stem(path: str) -> str:
    return path[len(SCHEDULE_DIR):].rsplit(".", 1)[0]


def _timezone_problem(name: str) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return f"{name!r} is not a time zone (an IANA name such as America/New_York)"
    return ""


def schedule_problems(path: str, raw: Any) -> List[str]:
    """What is wrong with one schedule file's shape; [] when nothing is."""
    if not isinstance(raw, dict):
        return [f"{path} must be a mapping of the schedule's settings (name, target, data, when, ...)"]
    problems: List[str] = []
    unknown = sorted(str(k) for k in raw if k not in SCHEDULE_KEYS)
    if unknown:
        problems.append(f"{path} sets {', '.join(unknown)}, which a declared schedule does not have")
    name = str(raw.get("name") or "")
    if name != _stem(path) or not NAME_RE.match(name):
        problems.append(f"{path}: name is the file's own name ({_stem(path)!r}), lowercase letters, digits and '-'")
    target = str(raw.get("target") or "").strip()
    if not target or any(ch.isspace() for ch in target):
        problems.append(f"{path}: target names the command the schedule runs")
    elif target.startswith("mcp.") or target.startswith("workflow_"):
        problems.append(f"{path}: target {target!r} is not a command (an MCP tool or a workflow is reached through "
                        "a command such as core.tool_execution or core.workflow_execution)")
    if "data" in raw and not isinstance(raw.get("data"), dict):
        problems.append(f"{path}: data is the target command's data, a mapping")
    when = raw.get("when")
    if not isinstance(when, dict):
        return problems + [f"{path}: when names cron or interval_seconds (a declared schedule recurs)"]
    unknown = sorted(str(k) for k in when if k not in WHEN_KEYS)
    if unknown:
        problems.append(f"{path}: when sets {', '.join(unknown)}; it has {', '.join(sorted(WHEN_KEYS))}")
    cron, interval = when.get("cron"), when.get("interval_seconds")
    if (cron is None) == (interval is None):
        problems.append(f"{path}: when names one of cron or interval_seconds")
    cadence = cadence_problem(cron, interval)
    if cadence:
        problems.append(f"{path}: when: {cadence}")
    zone = when.get("timezone")
    if zone is not None:
        if not isinstance(zone, str) or _timezone_problem(zone):
            problems.append(f"{path}: when.timezone {zone!r} is not a time zone (an IANA name such as America/New_York)")
        elif interval is not None:
            problems.append(f"{path}: when.timezone is the zone a cron expression is read in; an interval has none")
    runs = when.get("max_runs")
    if runs is not None and (not isinstance(runs, int) or isinstance(runs, bool) or runs < 1):
        problems.append(f"{path}: when.max_runs is a whole number, at least 1")
    until = when.get("until")
    if until is not None and not _iso_moment(until):
        problems.append(f"{path}: when.until is a date or an ISO 8601 time, such as 2027-12-31")
    run_as = raw.get("run_as")
    if run_as is not None and (not isinstance(run_as, str) or not run_as.strip() or "*" in run_as):
        problems.append(f"{path}: run_as names one principal of the bundle's run_as entries")
    if "enabled" in raw and not isinstance(raw.get("enabled"), bool):
        problems.append(f"{path}: enabled is true or false")
    return problems


def _iso_moment(value: Any) -> str:
    """``value`` as an ISO 8601 date or time string ("" when it is neither)."""
    from datetime import date, datetime

    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            return value
        except ValueError:
            return ""
    return ""


def normalized(raw: Dict[str, Any]) -> Dict[str, Any]:
    """A well-formed schedule file as the catalog keeps it: every field, its defaults filled in."""
    when = dict(raw.get("when") or {})
    return {
        "name": str(raw["name"]), "description": str(raw.get("description") or ""),
        "target": str(raw["target"]).strip(), "data": dict(raw.get("data") or {}),
        "cron": when.get("cron"), "interval_seconds": when.get("interval_seconds"),
        "timezone": when.get("timezone"), "until": _iso_moment(when["until"]) if when.get("until") is not None else None,
        "max_runs": when.get("max_runs"), "run_as": (str(raw["run_as"]).strip() if raw.get("run_as") else None),
        "enabled": bool(raw.get("enabled", True)),
    }


def read_declared_schedules(files: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The bundle's declared schedules (each well-formed file, normalized) and what is wrong with the others."""
    import yaml

    schedules: List[Dict[str, Any]] = []
    problems: List[str] = []
    for path in schedule_paths(files):
        content = files[path]
        try:
            raw = yaml.safe_load(content.decode("utf-8") if isinstance(content, bytes) else content)
        except (yaml.YAMLError, UnicodeDecodeError) as e:
            problems.append(f"{path} is not YAML: {e}")
            continue
        found = schedule_problems(path, raw)
        if found:
            problems.extend(found)
        else:
            schedules.append(normalized(raw))
    return schedules, problems


__all__ = [
    "CRON_FIELDS", "MIN_INTERVAL_SECONDS", "cadence_problem", "SCHEDULE_DIR", "normalized", "read_declared_schedules", "schedule_paths",
    "schedule_problems",
]
