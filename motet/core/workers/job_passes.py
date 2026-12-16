"""
Motet - Periodic Job Pass Reports

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Measures and reports every pass of a periodic platform job (the
    scheduler's interval tasks in ``motet.core.workers.schedule_tasks``):
    how long it took, how it ended (ran, failed with the error type, or
    skipped and why) and the counts the job returned. A pass that did work,
    was skipped by its lock or gap, failed or outlived its interval logs one
    line; a pass that ran, did nothing and finished within its interval logs
    none. Every job also logs a summary of its passes in this process every
    five minutes (passes by outcome, median and worst time, count totals), so
    a job that fires every 2 seconds writes 288 lines a day when idle.

Dependencies:
    - structlog: the pass, warning and summary lines
    - motet.core.distributed.alarms: a pass over its interval or its lock
      is an alarm (counted for ``/metrics`` and the operator's alert mail)
    - motet.core.workers.taskiq_app: the broker whose task labels carry each
      job's ``schedule=[{"interval": ...}]`` (read once per job, at its
      first pass)
    - motet.core.workers.concurrency_primitives: WorkerLock over the
      per-process summary windows

Usage:
    from motet.core.workers.job_passes import job_pass, reported_job

    @reported_job("imf.audit.ingest", saw=("tenants",))
    def ingest() -> dict: ...

    with job_pass("imf.seats.roll", lock_ttl_seconds=600) as current:
        if lock is None:
            return current.skipped("another run holds the job lock")
        return current.ran(roll())

Notes:
    - Events: ``platform_job_pass`` (info; error when the pass failed),
      ``platform_job_pass_over_interval`` (warning: the pass took longer
      than the job's interval), ``platform_job_pass_over_lock`` (error: it
      took longer than its lock TTL, so another pass could start beside
      it), ``platform_job_summary`` (info, per job every
      ``SUMMARY_SECONDS``). A pass writes at most one of the first three.
      The two over lines are raised as alarms (``platform_job_over_interval``
      and ``platform_job_over_lock``, label: the job), which count them.
    - Counts come from the job's own result (``job_counts``): a number as
      is, a list's length, a dict of numbers summed, a mapping of items its
      size; a result made only of its parts' reports (the catalog
      projection's families) is counted one level down as ``part.key``. ``saw`` names
      (``fnmatch`` patterns) the counts of items a pass only looked at and
      ``deferred`` those it left for a later pass; a name written
      ``key:size`` counts that key by its number of entries (the idle
      sweep's ``idle``, tenant to seconds idle); any other count that is
      not zero is work done (``did``), and a pass with work logs its line.
      A line and a summary list only the counts that are not zero.
    - A job that returns ``{"status": "skipped"}`` itself (a backend that
      observes no host, sleep off) is skipped by its own configuration and
      is quiet like an empty pass; a skip by the lock or the minimum gap
      always logs. A job that returns ``{"status": "error"}`` failed.
    - A pass that raises is reported (``error_type``) and the exception
      re-raised unchanged.
    - The summary windows are per process: each platform member reports
      the passes it ran.
"""

from __future__ import annotations

import fnmatch
import functools
import statistics
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta
from contextlib import contextmanager
from typing import Any, Callable, Dict, FrozenSet, Iterable, Iterator, List, Optional, Sequence, Tuple, TypeVar

import structlog

from motet.core.distributed.alarms import PLATFORM_JOB_OVER_INTERVAL, PLATFORM_JOB_OVER_LOCK, raise_alarm

from .concurrency_primitives import WorkerLock

logger = structlog.get_logger(__name__)

_T = TypeVar("_T")

# How often each job's summary line is written (per process).
SUMMARY_SECONDS = 300.0
# Result keys that are not counts.
_NOT_COUNTS = frozenset({"status", "reason", "error", "error_type", "job", "execution_time_ms", "seconds"})
_ERROR_CHARS = 300

RAN, SKIPPED, FAILED = "ran", "skipped", "failed"

_intervals: Dict[str, float] = {}
_windows: Dict[str, "_Window"] = {}
_windows_lock = WorkerLock()


def job_interval_seconds(name: str) -> Optional[float]:
    """The interval on the job's task label (``schedule=[{"interval": ...}]``), in seconds; None when it has none."""
    if name in _intervals:
        return _intervals[name]
    from .taskiq_app import broker

    task = broker.find_task(name)
    for entry in ((getattr(task, "labels", None) or {}).get("schedule") or []) if task is not None else []:
        interval = entry.get("interval") if isinstance(entry, dict) else None
        if isinstance(interval, timedelta):
            _intervals[name] = interval.total_seconds()
            return _intervals[name]
        if isinstance(interval, (int, float)) and not isinstance(interval, bool):
            _intervals[name] = float(interval)
            return _intervals[name]
    return None


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _count(value: Any) -> Optional[float]:
    """A value as one count: a number as is, a collection's size, a dict of numbers summed; None for anything else."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, (list, tuple, set, frozenset)):
        return len(value)
    if isinstance(value, dict):
        return sum(value.values()) if value and all(_number(v) for v in value.values()) else len(value)
    return None


SIZE_SUFFIX = ":size"


def _size(value: Any) -> Optional[float]:
    """A value counted by how many entries it has (a dict keyed by tenant or seat), else as ``_count``."""
    return len(value) if isinstance(value, (dict, list, tuple, set, frozenset)) else _count(value)


def job_counts(result: Any, sized: Iterable[str] = ()) -> Dict[str, float]:
    """The counts in a job's result (``_count`` each value; a key in ``sized`` by its number of entries).

    A result made only of its parts' reports (no ``status``, every value a dict: the catalog projection's
    families) is counted one level down, as ``part.key``.
    """
    if not isinstance(result, dict):
        return {}
    if result and "status" not in result and all(isinstance(v, dict) for v in result.values()):
        return {f"{part}.{key}": value for part, report in result.items()
                for key, value in _flat(report, sized).items()}
    return _flat(result, sized)


def _flat(result: Dict[str, Any], sized: Iterable[str] = ()) -> Dict[str, float]:
    counts: Dict[str, float] = {}
    by_size = frozenset(sized)
    for key, value in result.items():
        number = None if key in _NOT_COUNTS else _size(value) if key in by_size else _count(value)
        if number is not None:
            counts[key] = number
    return counts


def _named(key: str, names: Tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(key, name) for name in names)


@dataclass
class _Window:
    """One job's passes in this process since its last summary."""

    started: float
    durations: List[float] = field(default_factory=list)
    outcomes: Counter = field(default_factory=Counter)
    skip_reasons: Counter = field(default_factory=Counter)
    worked: int = 0
    over_interval: int = 0
    over_lock: int = 0
    counts: Dict[str, float] = field(default_factory=dict)


@dataclass
class JobPass:
    """One pass of a job, from its start to its report."""

    job: str
    lock_ttl_seconds: Optional[float]
    saw: Tuple[str, ...]
    deferred: Tuple[str, ...]
    started: float
    outcome: str = RAN
    result: Any = None
    reason: str = ""
    by_guard: bool = False
    error_type: str = ""
    error: str = ""
    # Counts named ``key:size`` in ``saw`` or ``deferred``: a dict keyed by tenant or seat, counted by its entries.
    sized: FrozenSet[str] = frozenset()

    def skipped(self, reason: str) -> Dict[str, Any]:
        """A firing the job's guard (its lock, its minimum gap) skipped; the task's result."""
        self.outcome, self.reason, self.by_guard = SKIPPED, reason, True
        skipped: Dict[str, Any] = {"status": "skipped", "reason": reason, "job": self.job}
        self.result = skipped
        return skipped

    def ran(self, result: _T) -> _T:
        """What the job returned, read for its outcome and counts; returned unchanged."""
        self.result = result
        report: Dict[str, Any] = result if isinstance(result, dict) else {}
        status = report.get("status")
        if status == "skipped":
            self.outcome, self.reason = SKIPPED, str(report.get("reason") or "")
        elif status == "error":
            self.outcome = FAILED
            self.error_type = str(report.get("error_type") or "error_status")
            self.error = str(report.get("error") or "")[:_ERROR_CHARS]
        return result


def _fields(current: JobPass, duration: float, interval: Optional[float]) -> Dict[str, Any]:
    counts = job_counts(current.result, current.sized)
    fields: Dict[str, Any] = {"job": current.job, "outcome": current.outcome,
                              "duration_ms": round(duration * 1000, 1), "interval_s": interval,
                              "lock_ttl_s": current.lock_ttl_seconds}
    if isinstance(current.result, dict) and current.result.get("status") not in (None, "success", "skipped", "error"):
        fields["status"] = current.result["status"]
    if current.reason:
        fields["reason"] = current.reason
    if current.outcome == FAILED:
        fields["error_type"] = current.error_type
        fields["error"] = current.error
    if counts:
        if any(counts.values()):
            fields["counts"] = {k: v for k, v in counts.items() if v}
        if current.saw:
            fields["saw"] = sum(v for k, v in counts.items() if _named(k, current.saw))
        if current.deferred:
            fields["deferred"] = sum(v for k, v in counts.items() if _named(k, current.deferred))
        fields["did"] = sum(_work(current, counts).values())
    return fields


def _work(current: JobPass, counts: Dict[str, float]) -> Dict[str, float]:
    """The counts of work done: every count the job does not name as looked at (``saw``) or left (``deferred``)."""
    return {k: v for k, v in counts.items() if not _named(k, current.saw) and not _named(k, current.deferred)}


def _did_work(current: JobPass) -> bool:
    return any(_work(current, job_counts(current.result, current.sized)).values())


def report(current: JobPass, duration: float) -> None:
    """Log the pass's line (when it is not quiet), its window, and the job's summary when one is due."""
    interval = job_interval_seconds(current.job)
    over_lock = current.lock_ttl_seconds is not None and duration > current.lock_ttl_seconds
    over_interval = interval is not None and duration > interval
    worked = current.outcome == RAN and _did_work(current)
    fields = _fields(current, duration, interval)
    if over_lock:
        raise_alarm(PLATFORM_JOB_OVER_LOCK, current.job, event="platform_job_pass_over_lock", **fields)
    elif over_interval:
        raise_alarm(PLATFORM_JOB_OVER_INTERVAL, current.job, event="platform_job_pass_over_interval",
                    level="warning", **fields)
    elif current.outcome == FAILED:
        logger.error("platform_job_pass", **fields)
    elif worked or current.by_guard:
        logger.info("platform_job_pass", **fields)
    _window_add(current, duration, worked, over_interval, over_lock, interval)


def _window_add(current: JobPass, duration: float, worked: bool, over_interval: bool, over_lock: bool,
                interval: Optional[float]) -> None:
    now = time.monotonic()
    due: Optional[_Window] = None
    with _windows_lock:
        window = _windows.get(current.job)
        if window is None:
            window = _windows[current.job] = _Window(started=now)
        window.durations.append(duration)
        window.outcomes[current.outcome] += 1
        if current.outcome == SKIPPED:
            window.skip_reasons[current.reason or "unknown"] += 1
        window.worked += int(worked)
        window.over_interval += int(over_interval)
        window.over_lock += int(over_lock)
        for key, value in job_counts(current.result, current.sized).items():
            if value:
                window.counts[key] = window.counts.get(key, 0) + value
        if now - window.started >= SUMMARY_SECONDS:
            due = _windows.pop(current.job)
    if due is not None:
        _summarize(current.job, due, now, interval, current.lock_ttl_seconds)


def _summarize(job: str, window: _Window, now: float, interval: Optional[float],
               lock_ttl_seconds: Optional[float]) -> None:
    logger.info("platform_job_summary", job=job, window_s=round(now - window.started, 1),
                passes=len(window.durations), ran=window.outcomes[RAN], skipped=window.outcomes[SKIPPED],
                failed=window.outcomes[FAILED], worked=window.worked,
                median_ms=round(statistics.median(window.durations) * 1000, 1),
                worst_ms=round(max(window.durations) * 1000, 1),
                over_interval=window.over_interval, over_lock=window.over_lock,
                interval_s=interval, lock_ttl_s=lock_ttl_seconds,
                skip_reasons=dict(window.skip_reasons), counts=window.counts)


@contextmanager
def job_pass(name: str, *, lock_ttl_seconds: Optional[float] = None, saw: Sequence[str] = (),
             deferred: Sequence[str] = ()) -> Iterator[JobPass]:
    """Measure one pass of ``name`` and report it when the block ends; an exception is reported and re-raised."""
    names = (*saw, *deferred)
    current = JobPass(job=name, lock_ttl_seconds=lock_ttl_seconds,
                      saw=tuple(n.removesuffix(SIZE_SUFFIX) for n in saw),
                      deferred=tuple(n.removesuffix(SIZE_SUFFIX) for n in deferred), started=time.monotonic(),
                      sized=frozenset(n.removesuffix(SIZE_SUFFIX) for n in names if n.endswith(SIZE_SUFFIX)))
    try:
        yield current
    except BaseException as exc:
        current.outcome, current.error_type, current.error = FAILED, type(exc).__name__, str(exc)[:_ERROR_CHARS]
        _report_quietly(current)
        raise
    _report_quietly(current)


def _report_quietly(current: JobPass) -> None:
    """Report the pass; a fault in the report is logged, never the job's outcome."""
    try:
        report(current, time.monotonic() - current.started)
    except Exception as exc:
        logger.warning("platform_job_pass_unreported", job=current.job, error=str(exc), error_type=type(exc).__name__)


def reported_job(name: str, *, saw: Sequence[str] = (), deferred: Sequence[str] = ()
                 ) -> Callable[[Callable[..., Dict[str, Any]]], Callable[..., Dict[str, Any]]]:
    """Report every pass of a periodic job that takes no job lock (``platform_job`` reports its own)."""

    def wrap(fn: Callable[..., Dict[str, Any]]) -> Callable[..., Dict[str, Any]]:
        @functools.wraps(fn)
        def run(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            with job_pass(name, saw=saw, deferred=deferred) as current:
                return current.ran(fn(*args, **kwargs))

        run.report_job_name = name  # type: ignore[attr-defined]
        run.lock_ttl_seconds = None  # type: ignore[attr-defined]
        run.report_counts = (tuple(saw), tuple(deferred))  # type: ignore[attr-defined]
        return run

    return wrap


def reset_for_tests() -> None:
    """Forget every summary window and cached interval."""
    with _windows_lock:
        _windows.clear()
    _intervals.clear()


__all__ = ["FAILED", "JobPass", "RAN", "SKIPPED", "SUMMARY_SECONDS", "job_counts", "job_interval_seconds",
           "job_pass", "report", "reported_job", "reset_for_tests"]
