"""
Motet - Alarms: counted conditions an operator alerts on

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    A few conditions mean data was lost or a guard stood down, and nothing
    else in the system would say so: entries of an ingested stream trimmed
    before the platform wrote them to the record, a budget check that let
    a call through because Valkey did not answer, an ingested stream holding an entry the
    platform has not written for over 30 seconds (pages that refresh from
    the record go quiet), a tenant Valkey that woke on a copy older than its
    last sleep (discarded and rebuilt from the records), a people sweep that
    reached its cap on organizations and left the rest unswept, a periodic
    platform job whose pass outran its interval (the next firing skips) or
    its lock (a second pass could start beside it). Each is an alarm: one
    log line with its facts, and a counter the API exports on ``/metrics``
    as ``motet_alarm_total{alarm,label}``; the platform alerts process
    (``motet.core.observability.platform_alerts``) mails the operator's
    alert list when one rises.
    The counters live in Valkey (``motet:alarms:{name}``, a hash by label)
    and survive a restart; a Valkey outage while raising one loses only the
    count, never the log line.

Dependencies:
    - motet.core.distributed.redis_manager: the sync client the counters are kept with
    - motet.core.distributed.tenant_keys: ``product_key`` for the ``motet:`` family

Usage:
    from motet.core.distributed.alarms import raise_alarm, read_alarms
    raise_alarm("budget_check_failed_open", "acme", error="connection refused")
    raise_alarm(PLATFORM_JOB_OVER_INTERVAL, "imf.seats.observe", event="platform_job_pass_over_interval",
                level="warning", duration_ms=4100.0)
    read_alarms()   # {"budget_check_failed_open": {"acme": 1}, ...}

Notes:
    - ``ALARMS`` names every alarm; ``read_alarms`` reads only those, so the
      export is a fixed set of series.
    - A label is the tenant, the stream kind or the job; an alarm without
      one counts under ``""``.
    - The line is ``alarm_<name>`` at error level unless the caller names
      its own (the job pass alarms keep their pass line, ``event`` and
      ``level``).
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

import structlog

from motet.core.distributed.tenant_keys import product_key
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

#: Entries of an ingested stream (audit, cost, changes, seat usage) were trimmed before the platform wrote them.
INGEST_ENTRIES_LOST = "ingest_entries_lost"
#: A budget check allowed a call because the usage counters could not be read.
BUDGET_CHECK_FAILED_OPEN = "budget_check_failed_open"
#: An ingested stream still held an entry older than the ingest's lag limit after a pass (label: the stream kind).
INGEST_LAGGING = "ingest_lagging"
#: A tenant Valkey woke on a copy older than its last sleep and was discarded and rebuilt from the records (label: tenant).
TENANT_VALKEY_STALE_COPY = "tenant_valkey_stale_copy"
#: A tenant Valkey whose record says it runs did not answer twice in a pass of its check, which restarts it (label: tenant).
TENANT_VALKEY_NOT_ANSWERING = "tenant_valkey_not_answering"

#: The people sweep listed as many organizations as it reads and skipped any beyond them (no label).
PEOPLE_SWEEP_TRUNCATED = "people_sweep_truncated"
#: A periodic platform job's pass took longer than its interval: the next firing skips (label: the job).
PLATFORM_JOB_OVER_INTERVAL = "platform_job_over_interval"
#: A periodic platform job's pass took longer than its lock: a second pass could start beside it (label: the job).
PLATFORM_JOB_OVER_LOCK = "platform_job_over_lock"

ALARMS: Tuple[str, ...] = (INGEST_ENTRIES_LOST, BUDGET_CHECK_FAILED_OPEN, INGEST_LAGGING, TENANT_VALKEY_STALE_COPY,
                           TENANT_VALKEY_NOT_ANSWERING,
                           PEOPLE_SWEEP_TRUNCATED, PLATFORM_JOB_OVER_INTERVAL, PLATFORM_JOB_OVER_LOCK)
CLIENT_ID = "alarms"


def alarm_key(name: str) -> str:
    return product_key(f"alarms:{name}")


def raise_alarm(name: str, label: str = "", *, redis: Optional[Any] = None, event: Optional[str] = None,
                level: str = "error", **facts: Any) -> None:
    """Log the condition (``alarm_<name>`` at error, or the caller's ``event`` and ``level``) and count it under ``label``."""
    if name not in ALARMS:
        raise ValueError(f"unknown alarm {name!r}")
    getattr(logger, level)(event or f"alarm_{name}", alarm=name, label=label, **facts)
    try:
        if redis is None:
            from motet.core.distributed.redis_manager import get_sync_redis_client

            redis = get_sync_redis_client(CLIENT_ID)
        redis.hincrby(alarm_key(name), label or "", 1)
    except Exception as exc:  # the log line above is the alarm; the count is best effort
        logger.warning("alarm_count_failed", alarm=name, label=label, error=str(exc), error_type=type(exc).__name__)


def read_alarms(*, redis: Optional[Any] = None) -> Dict[str, Dict[str, int]]:
    """Every alarm's counts by label (an alarm never raised has an empty dict); raises on a Valkey failure."""
    if redis is None:
        from motet.core.distributed.redis_manager import get_sync_redis_client

        redis = get_sync_redis_client(CLIENT_ID)
    out: Dict[str, Dict[str, int]] = {}
    for name in ALARMS:
        raw = redis.hgetall(alarm_key(name)) or {}
        out[name] = {redis_text(label): int(redis_text(count) or 0) for label, count in raw.items()}
    return out


def metrics_lines(counts: Dict[str, Dict[str, int]]) -> str:
    """The alarm counters as Prometheus text (``motet_alarm_total{alarm,label}``)."""
    lines = ["# HELP motet_alarm_total Conditions that lost data or stood a guard down; alert on any increase.",
             "# TYPE motet_alarm_total counter"]
    for name in ALARMS:
        by_label = counts.get(name) or {}
        if not by_label:
            lines.append(f'motet_alarm_total{{alarm="{name}",label=""}} 0')
        for label, count in sorted(by_label.items()):
            safe = str(label).replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'motet_alarm_total{{alarm="{name}",label="{safe}"}} {int(count)}')
    return "\n".join(lines) + "\n"


__all__ = ["ALARMS", "BUDGET_CHECK_FAILED_OPEN", "INGEST_ENTRIES_LOST", "INGEST_LAGGING", "PEOPLE_SWEEP_TRUNCATED",
           "PLATFORM_JOB_OVER_INTERVAL", "PLATFORM_JOB_OVER_LOCK", "TENANT_VALKEY_STALE_COPY", "alarm_key",
           "metrics_lines", "raise_alarm", "read_alarms"]
