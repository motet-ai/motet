"""
Motet - Cron Utilities

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Comprehensive cron utilities for the Motet distributed framework.
    Provides cron expression validation, next execution time calculation,
    and human-readable cron descriptions. Includes error handling and
    comprehensive logging for schedule management.

Dependencies:
    - datetime: Time and date handling for cron calculations
    - croniter: Cron expression parsing and calculation
    - structlog: Structured logging
    - typing: Type hints and annotations

Usage:
    from motet.core.orchestration.scheduling.cron_utils import (
        validate_cron_expression, get_next_execution_from_cron, describe_cron_expression
    )
    
    # Validate cron expression
    is_valid = validate_cron_expression("0 9 * * MON-FRI")
    
    # Get next execution time
    next_time = get_next_execution_from_cron("0 9 * * MON-FRI")
    
    # Get human-readable description
    description = describe_cron_expression("0 9 * * MON-FRI")

Notes:
    - Provides cron expression validation and error handling
    - Includes next execution time calculation with timezone support
    - Supports human-readable cron descriptions
    - Includes comprehensive error handling and logging
    - Supports various cron expression formats and patterns
    - Integrates with distributed scheduling system
    - Includes timezone-aware execution time calculations
"""


from datetime import datetime, timezone
from typing import Dict, List, Optional

import structlog

logger = structlog.get_logger(__name__)


def _croniter(*args, **kwargs):
    """croniter, imported on first use: workers load this module but only
    the scheduler and API evaluate cron expressions, and the slim worker
    image does not carry croniter."""
    from croniter import croniter

    return croniter(*args, **kwargs)


class CronExpressionError(Exception):
    """Exception raised for invalid cron expressions"""
    pass


def timezone_problem(name: Optional[str]) -> str:
    """Why ``name`` is not an IANA time zone a cron schedule can be read in ("" when it is, or when there is none)."""
    if not name:
        return ""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return f"{name!r} is not a time zone (an IANA name such as America/New_York)"
    return ""


def validate_cron_expression(cron_expression: str) -> bool:
    """
    Validate a cron expression.
    
    Args:
        cron_expression: The cron expression to validate (e.g., "0 9 * * MON-FRI")
        
    Returns:
        True if the cron expression is valid, False otherwise
    """
    try:
        # Try to create a croniter instance to validate the expression
        _croniter(cron_expression)
        return True
    except Exception as e:
        logger.debug("Invalid cron expression",
                    cron_expression=cron_expression,
                    error=str(e))
        return False


def get_next_execution_from_cron(cron_expression: str,
                                base_time: Optional[datetime] = None,
                                tz_name: Optional[str] = None) -> Optional[datetime]:
    """
    Calculate the next execution time from a cron expression.

    Args:
        cron_expression: The cron expression (e.g., "0 9 * * MON-FRI")
        base_time: The base time to calculate from (defaults to current UTC time)
        tz_name: The IANA time zone the expression is read in (UTC when None): "0 9 * * *" in
            America/New_York is 09:00 there, across daylight saving

    Returns:
        The next execution datetime (in UTC when a time zone is named), or None if the cron expression is invalid

    Raises:
        CronExpressionError: If the cron expression is invalid
    """
    try:
        if base_time is None:
            base_time = datetime.utcnow()
        if tz_name:
            from zoneinfo import ZoneInfo

            aware = base_time if base_time.tzinfo else base_time.replace(tzinfo=timezone.utc)
            cron = _croniter(cron_expression, aware.astimezone(ZoneInfo(tz_name)))
            next_execution = cron.get_next(datetime).astimezone(timezone.utc)
        else:
            cron = _croniter(cron_expression, base_time)
            next_execution = cron.get_next(datetime)
        
        logger.debug("Calculated next execution from cron",
                    cron_expression=cron_expression,
                    base_time=base_time.isoformat(),
                    next_execution=next_execution.isoformat())
        
        return next_execution
        
    except Exception as e:
        logger.error("Failed to calculate next execution from cron",
                    cron_expression=cron_expression,
                    base_time=base_time.isoformat() if base_time else None,
                    error=str(e), exc_info=True)
        raise CronExpressionError(f"Invalid cron expression '{cron_expression}': {e}")


def get_previous_execution_from_cron(cron_expression: str,
                                   base_time: Optional[datetime] = None) -> Optional[datetime]:
    """
    Calculate the previous execution time from a cron expression.
    
    Args:
        cron_expression: The cron expression (e.g., "0 9 * * MON-FRI")
        base_time: The base time to calculate from (defaults to current UTC time)
        
    Returns:
        The previous execution datetime, or None if the cron expression is invalid
        
    Raises:
        CronExpressionError: If the cron expression is invalid
    """
    try:
        if base_time is None:
            base_time = datetime.utcnow()
            
        # Create croniter instance
        cron = _croniter(cron_expression, base_time)
        
        # Get the previous execution time
        previous_execution = cron.get_prev(datetime)
        
        logger.debug("Calculated previous execution from cron",
                    cron_expression=cron_expression,
                    base_time=base_time.isoformat(),
                    previous_execution=previous_execution.isoformat())
        
        return previous_execution
        
    except Exception as e:
        logger.error("Failed to calculate previous execution from cron",
                    cron_expression=cron_expression,
                    base_time=base_time.isoformat() if base_time else None,
                    error=str(e), exc_info=True)
        raise CronExpressionError(f"Invalid cron expression '{cron_expression}': {e}")


_WEEKDAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
_WEEKDAY_NUMBERS = {name[:3].upper(): number for number, name in enumerate(_WEEKDAYS)}


def _values(field: str, names: Dict[str, int], low: int, high: int) -> Optional[List[int]]:
    """A cron field's values ("1,3", "1-5", "MON-FRI"), or None for a field with a step or anything else."""
    out: List[int] = []
    for part in field.upper().split(","):
        found = [names.get(end, int(end) if end.isdigit() else None) for end in part.split("-")]
        ends = [end for end in found if end is not None and low <= end <= high]
        if len(found) > 2 or len(ends) != len(found) or ends[0] > ends[-1]:
            return None
        out.extend(range(ends[0], ends[-1] + 1))
    return out


def _joined(words: List[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def _clock(hour: int, minute: int) -> str:
    if minute == 0 and hour in (0, 12):
        return "midnight" if hour == 0 else "noon"
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def _step(field: str, whole: int) -> Optional[int]:
    """``*/n`` when n divides ``whole``, so the gap between runs is always n."""
    if field.startswith("*/") and field[2:].isdigit() and int(field[2:]) > 0 and whole % int(field[2:]) == 0:
        return int(field[2:])
    return None


def _cron_words(minute: str, hour: str, day: str, month: str, weekday: str) -> Optional[str]:
    """Words for the common shapes; None for any other, so a description is never a guess."""
    if month != "*":
        return None
    every_day = day == "*" and weekday == "*"
    if every_day and hour == "*":
        if minute == "*":
            return "Every minute"
        if _step(minute, 60):
            return f"Every {_step(minute, 60)} minutes"
        if minute.isdigit():
            return "Every hour" if int(minute) == 0 else f"Every hour at {int(minute)} minutes past"
        return None
    if every_day and _step(hour, 24) and minute.isdigit():
        past = f" at {int(minute)} minutes past" if int(minute) else ""
        return f"Every {_step(hour, 24)} hours{past}"
    hours = _values(hour, {}, 0, 23)
    if hours is None or not minute.isdigit() or int(minute) > 59:
        return None
    at = f"at {_joined([_clock(h, int(minute)) for h in hours])}"
    if every_day:
        return f"Every day {at}"
    if day == "*":
        days = _values(weekday, _WEEKDAY_NUMBERS, 0, 7)
        if days is None:
            return None
        chosen = sorted({d % 7 for d in days}, key=lambda d: (d - 1) % 7)
        if chosen == [1, 2, 3, 4, 5]:
            return f"Weekdays {at}"
        return f"Every {_joined([_WEEKDAYS[d] for d in chosen])} {at}"
    if weekday == "*":
        dates = _values(day, {}, 1, 31)
        if dates is None:
            return None
        if dates == [1]:
            return f"First day of every month {at}"
        return f"On day {_joined([str(d) for d in dates])} of every month {at}"
    return None  # both a date and a weekday: cron runs on either, which the raw expression says best


def describe_cron_expression(cron_expression: str) -> str:
    """
    A cron expression in words.

    Args:
        cron_expression: The cron expression to describe

    Returns:
        Words such as "Weekdays at 9:00 AM"; an expression with no plain form is named as written.
    """
    if not validate_cron_expression(cron_expression):
        return f"Invalid cron expression: {cron_expression}"
    parts = cron_expression.split()
    words = _cron_words(*parts) if len(parts) == 5 else None
    return words or f"On the cron schedule “{cron_expression}”"


def duration_words(seconds: int) -> str:
    """``5400`` as "90 minutes": the largest unit that divides it."""
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size and seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    return f"{seconds} second{'' if seconds == 1 else 's'}"


def _zone_words(timezone_name: Optional[str]) -> str:
    """``America/New_York`` as "New York time"."""
    zone = " ".join(str(timezone_name or "UTC").split())[:60]
    if zone.startswith("Etc/GMT"):
        return f"{zone} time"  # its sign reads backwards, so the whole name stays
    return f"{zone.rsplit('/', 1)[-1].replace('_', ' ')} time"


def describe_recurrence(cron_expression: Optional[str], interval_seconds: Optional[int],
                        timezone_name: Optional[str]) -> str:
    """
    How often a recurring schedule fires: the one wording approval cards and schedule listings show.

    Args:
        cron_expression: Its cron expression, which is used before an interval
        interval_seconds: Its interval, for a schedule with no cron expression
        timezone_name: The zone the cron expression is read in (UTC when None)

    Returns:
        Words such as "Every day" or "Weekdays at 9:00 AM (UTC time)"; "" when the schedule names neither.
    """
    if cron_expression:
        words = describe_cron_expression(cron_expression)
        # A time of day is read in the schedule's zone; "every 5 minutes" is the same in every zone.
        if any(mark in words for mark in (":", "midnight", "noon", "cron schedule")):
            words = f"{words} ({_zone_words(timezone_name)})"
        return words
    if interval_seconds:
        words = duration_words(interval_seconds)
        return f"Every {words[2:] if words.startswith('1 ') else words}"
    return ""


def is_time_for_cron_execution(cron_expression: str,
                              last_execution: Optional[datetime] = None,
                              current_time: Optional[datetime] = None) -> bool:
    """
    Check if it's time to execute based on a cron expression.
    
    Args:
        cron_expression: The cron expression
        last_execution: The last execution time (optional)
        current_time: The current time to check against (defaults to UTC now)
        
    Returns:
        True if it's time to execute, False otherwise
    """
    try:
        if current_time is None:
            current_time = datetime.utcnow()
        
        # If no last execution, check if we should execute now
        if last_execution is None:
            # Get the previous scheduled time from cron
            prev_execution = get_previous_execution_from_cron(cron_expression, current_time)
            # If the previous scheduled time was recent (within the last minute),
            # we should execute now
            if prev_execution and (current_time - prev_execution).total_seconds() < 60:
                return True
            return False
        
        # Get the next execution time after the last execution
        next_execution = get_next_execution_from_cron(cron_expression, last_execution)
        
        # Check if the current time has passed the next execution time
        return next_execution is not None and current_time >= next_execution
        
    except Exception as e:
        logger.error("Failed to check cron execution time",
                    cron_expression=cron_expression,
                    last_execution=last_execution.isoformat() if last_execution else None,
                    current_time=current_time.isoformat() if current_time else None,
                    error=str(e), exc_info=True)
        return False
