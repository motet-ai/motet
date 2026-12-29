"""
Motet - Platform Alerts: mail the operator when the platform needs a person

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-25

Description:
    The ``alerts`` service of a hosted stack: a small process on the main
    host that checks the platform every 30 seconds and mails the operator's
    alert list (``alert_mail``) when

    - an alarm counter rose (``motet:alarms:<name>``: data lost, a guard
      stood down, the ingest or a periodic job falling behind);
    - the platform line ``GET /health`` shows is not ``ok`` (``stale``,
      ``down``, ``degraded`` or ``unknown``), or fewer platform members have
      been live than the stack runs for ``MEMBERS_SHORT_SECONDS``;
    - the platform Valkey does not answer, which hides both of the above.

    It reads the platform Valkey directly with the functions ``/health`` and
    ``/metrics`` use, and nothing else: it keeps working while the API,
    Postgres, Keycloak or the platform workers are down. Its list and mail
    server come from its own environment. What it has mailed, and the alarm
    counts it last saw, are kept in a JSON file on its volume, so a restart
    neither repeats nor misses an alarm.

Dependencies:
    - motet.core.observability.alert_mail: the list, the mail and the open/remind/clear book
    - motet.core.distributed.alarms: ``read_alarms``, the alarm counters
    - motet.core.workers.platform_member: ``platform_status``, the platform line of ``/health``

Usage:
    python -m motet.core.observability.platform_alerts --source motet.example.com --platform-members 2
    python -m motet.core.observability.platform_alerts --source motet.example.com --test   # one test message

Notes:
    - One condition per alarm (not per label), so a burst across many
      tenants is one message listing them.
    - The first pass only records the counters: alarms raised before the
      process ever ran are not mailed.
    - A counter lower than last seen (a Valkey that lost its data) counts
      from zero.
    - A deploy replaces the platform members one at a time, so one is away
      for a short while on every deploy, on more than one pass. A member
      short is mailed only once every pass for ``MEMBERS_SHORT_SECONDS`` saw
      it; no member at all is ``platform_health``, mailed at once.
    - While Valkey does not answer, the other conditions stay as they were:
      none clears for want of being seen.
    - Without a list or a mail server it checks and logs, and sends nothing.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

import structlog

from motet.core.observability.alert_mail import AlertBook, MailSettings, deliver, send_alert

logger = structlog.get_logger(__name__)

PASS_SECONDS = 30.0
STATE_PATH = Path("/var/lib/motet-alerts/state.json")
ALARM_COUNTS = "alarm_counts"
VALKEY = "platform_valkey"
HEALTH = "platform_health"
MEMBERS = "platform_members"
# How long fewer members than the stack runs must be live before it is mailed: longer than a deploy's one-at-a-time
# replacement of both.
MEMBERS_SHORT_SECONDS = 120.0
MEMBERS_SHORT_SINCE = "members_short_since"


def _alarm_rises(counts: Mapping[str, Mapping[str, int]],
                 last: Mapping[str, Mapping[str, int]]) -> Dict[str, str]:
    seen: Dict[str, str] = {}
    for name, by_label in counts.items():
        before = last.get(name) or {}
        rises = []
        for label, count in sorted(by_label.items()):
            prior = int(before.get(label, 0))
            rise = count - prior if count >= prior else count
            if rise > 0:
                rises.append(f"{label or '-'} +{rise} ({count} in all)")
        if rises:
            seen[f"alarm:{name}"] = f"alarm {name} rose: {', '.join(rises)}"
    return seen


def _platform_line(status: Mapping[str, Any], members: int) -> Dict[str, str]:
    seen: Dict[str, str] = {}
    state = status.get("status")
    if state != "ok":
        detail = [f"platform {state}"]
        if status.get("heartbeat_age_seconds") is not None:
            detail.append(f"freshest heartbeat {status['heartbeat_age_seconds']} s old")
        if status.get("missing_commands"):
            detail.append(f"missing commands {', '.join(status['missing_commands'])}")
        if status.get("error"):
            detail.append(str(status["error"]))
        seen[HEALTH] = "; ".join(detail)
    live = int(status.get("members_live") or 0)
    if members and state in ("ok", "degraded") and live < members:
        seen[MEMBERS] = f"{live} of {members} platform members live"
    return seen


def _hold_brief_shortage(book: AlertBook, seen: Dict[str, str], *, now: float) -> None:
    """Take the members condition out of ``seen`` until it has been there on every pass for ``MEMBERS_SHORT_SECONDS``."""
    if MEMBERS not in seen:
        book.extra.pop(MEMBERS_SHORT_SINCE, None)
        return
    since = float(book.extra.setdefault(MEMBERS_SHORT_SINCE, now))
    if now - since < MEMBERS_SHORT_SECONDS:
        logger.info("platform_members_short", text=seen.pop(MEMBERS), seconds=round(now - since))


def check(book: AlertBook, *, members: int, client: Any = None) -> Tuple[Dict[str, str], bool]:
    """What this pass saw (condition key to description) and whether unseen conditions must stay open."""
    from motet.core.distributed.alarms import read_alarms
    from motet.core.workers.platform_member import platform_status

    try:
        counts = read_alarms(redis=client)
    except Exception as exc:
        logger.error("platform_alerts_valkey_failed", error=str(exc), error_type=type(exc).__name__)
        return {VALKEY: f"the platform Valkey does not answer: {type(exc).__name__}: {exc}"}, True
    last = book.extra.get(ALARM_COUNTS)
    book.extra[ALARM_COUNTS] = counts
    seen = _alarm_rises(counts, last) if isinstance(last, dict) else {}
    seen.update(_platform_line(platform_status(client), members))
    _hold_brief_shortage(book, seen, now=time.time())
    return seen, False


def run_pass(book: AlertBook, settings: Optional[MailSettings], *, source: str, members: int,
             client: Any = None) -> int:
    """One check: mail what opened, is still open or cleared; the number of messages not sent."""
    seen, hold = check(book, members=members, client=client)
    for key, text in seen.items():
        logger.warning("platform_alert_condition", condition=key, text=text)
    notices = book.observe(seen, now=time.time(), hold=hold)
    errors = deliver(book, notices, settings, source) if settings and notices else []
    book.save()
    for error in errors:
        logger.error("platform_alert_not_sent", error=error, recipients=len(settings.recipients) if settings else 0)
    return len(errors)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="platform_alerts", description="Mail the operator's alert list.")
    parser.add_argument("--source", required=True, help="The stack's name, in every subject")
    parser.add_argument("--platform-members", type=int, default=0, help="Platform members the stack runs (0: no check)")
    parser.add_argument("--state", default=str(STATE_PATH), help="Where open conditions and last counts are kept")
    parser.add_argument("--test", action="store_true", help="Send one test message to the list and exit")
    args = parser.parse_args(argv)
    from motet.core.observability.logging import setup_logging
    from motet.core.workers.concurrency_primitives import worker_sleep

    setup_logging()
    settings = MailSettings.from_env(os.environ)
    if args.test:
        if settings is None:
            logger.error("platform_alerts_no_list", detail="MOTET_ALERT_EMAILS or MOTET_SMTP_HOST is not set")
            return 1
        send_alert(settings, f"[{args.source}] test: alerts reach this list",
                   f"A test alert from the platform alerts service of {args.source}.\n")
        logger.info("platform_alerts_test_sent", recipients=list(settings.recipients))
        return 0
    if settings is None:
        logger.warning("platform_alerts_no_list", detail="MOTET_ALERT_EMAILS or MOTET_SMTP_HOST is not set: no mail")
    else:
        logger.info("platform_alerts_started", recipients=len(settings.recipients), members=args.platform_members)
    book = AlertBook(Path(args.state))
    while True:
        started = time.monotonic()
        try:
            run_pass(book, settings, source=args.source, members=args.platform_members)
        except Exception as exc:
            logger.error("platform_alerts_pass_failed", error=str(exc), error_type=type(exc).__name__, exc_info=True)
        worker_sleep(max(1.0, PASS_SECONDS - (time.monotonic() - started)))


if __name__ == "__main__":
    sys.exit(main())
