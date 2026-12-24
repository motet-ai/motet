"""
Motet - Stopped Schedule Notices

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    Tells people when a schedule ends ``failed``. ``announce_stop`` runs once
    per stop, from the run that ended it (``ScheduledCommandManager.
    record_execution_result``, inside the fire's wake of the tenant): it
    publishes ``core.schedule_stopped`` on the organization's event bus, so
    a bundle's handler or an app's backend can react, and queues the stop
    in the platform Valkey for each person to mail. ``mail_due`` is the
    platform job's pass: it mails each waiting person at most once every
    ``MAIL_GAP_SECONDS`` (10 minutes), one message that lists every
    schedule of theirs that stopped since, with its name, its failed runs
    and a link, never its error (read after sign-in).

    Who is mailed (``mail_recipients``): the schedule's owner when the
    principal directory has an address for them; the organization's admins
    when the owner is a service principal, a seat, unknown or has no
    address; nobody for a person an organization's own identity provider
    signs in (``idp:``): an app's end user hears through the app, which
    hears the event.

Dependencies:
    - motet.core.workers.core_events: publish_core_event, the event
    - motet.core.security.principal_directory: addresses, kinds and admins (catalog database)
    - motet.core.observability.alert_mail: the stack's mail server (MOTET_SMTP_*)
    - motet.core.distributed.redis_manager: the platform Valkey (the queue and the per-person gap)
    - motet.core.orchestration.scheduling.storage: the schedule's name and status at mail time

Usage:
    from motet.core.orchestration.scheduling.stop_notices import announce_stop, mail_due

    announce_stop(schedule)          # the run that ended it, once
    mail_due()                       # the platform job, every minute

Notes:
    - The queue is the platform Valkey (``motet:schedule_stops:*``): the
      job reads no tenant's own Valkey and wakes no tenant.
    - A schedule resumed or deleted before its mail is left out of it.
    - Without a mail server (``MOTET_SMTP_HOST`` unset) the queue is
      dropped with a log line: the event still goes out.
    - A mail that could not be sent is queued again for the next pass,
      unless the mail server refused its address for good (a 5xx answer
      to the recipient): that one is dropped with a warning, since
      sending it again cannot help.
"""

from __future__ import annotations

import os
import smtplib
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import structlog

from .models import ScheduleMetadata, ScheduleStatus, ScheduleType

logger = structlog.get_logger(__name__)

MAIL_GAP_SECONDS = 600
WAITING_KEY = "motet:schedule_stops:waiting"
QUEUE_PREFIX = "motet:schedule_stops:queue:"
MAILED_PREFIX = "motet:schedule_stops:mailed:"
#: How many waiting people one pass mails at most; the rest wait for the next pass.
MAX_PER_PASS = 200
_SEPARATOR = "\t"
SERVICE_OWNER_PREFIXES = ("service:", "service-account:", "seat:")


def _platform_valkey() -> Any:
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client("platform_jobs")


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


def _directory() -> Any:
    from motet.core.security.principal_directory import directory_enabled, get_principal_directory

    return get_principal_directory() if directory_enabled() else None


def _admins(tenant_id: str, directory: Any) -> List[str]:
    from motet.core.security.platform_roles import TENANT_ADMIN_ROLE

    return [entry.principal_id for entry in directory.people(tenant_id)
            if TENANT_ADMIN_ROLE in entry.roles and entry.email]


def mail_recipients(tenant_id: str, owner: Optional[str], *, directory: Any = None) -> List[str]:
    """Who is mailed about a stopped schedule of ``owner``'s: its owner, else the organization's admins, or nobody."""
    from motet.core.security.principal_directory import PERSON
    from motet.core.security.provider_principals import provider_id_of

    owner = str(owner or "")
    if provider_id_of(owner):
        return []
    directory = directory if directory is not None else _directory()
    if directory is None:
        return []
    if owner and not owner.startswith(SERVICE_OWNER_PREFIXES):
        entry = directory.lookup([tenant_id], [owner]).get(owner)
        if entry is not None and entry.kind == PERSON and entry.email and not entry.provider:
            return [owner]
    return _admins(tenant_id, directory)


def _event_data(schedule: ScheduleMetadata) -> Dict[str, Any]:
    return {
        "schedule_id": schedule.schedule_id,
        "status": ScheduleStatus.FAILED.value,
        "name": schedule.name or "",
        "command_type": schedule.command_type,
        "principal_id": schedule.created_by or "",
        "project_id": schedule.project_id or "",
        "failed_runs": schedule.consecutive_failures,
        "recurring": schedule.schedule_type not in (ScheduleType.DELAYED, ScheduleType.IMMEDIATE),
    }


def announce_stop(schedule: ScheduleMetadata, *, redis: Any = None, directory: Any = None) -> List[str]:
    """Publish ``core.schedule_stopped`` and queue the stop for each person to mail; who it queued. Never raises."""
    from motet.core.workers.core_events import SCHEDULE_STOPPED, publish_core_event

    tenant_id = str(schedule.tenant_id or "")
    publish_core_event(SCHEDULE_STOPPED, _event_data(schedule), tenant_id=tenant_id,
                       source="scheduler", project_id=schedule.project_id or "")
    try:
        recipients = mail_recipients(tenant_id, schedule.created_by, directory=directory)
        redis = redis if redis is not None else _platform_valkey()
        for principal_id in recipients:
            redis.rpush(f"{QUEUE_PREFIX}{tenant_id}:{principal_id}", schedule.schedule_id)
            redis.sadd(WAITING_KEY, f"{tenant_id}{_SEPARATOR}{principal_id}")
        logger.info("schedule_stop_announced", schedule_id=schedule.schedule_id, tenant_id=tenant_id,
                    recipients=len(recipients))
        return recipients
    except Exception as exc:
        logger.warning("schedule_stop_mail_not_queued", schedule_id=schedule.schedule_id, tenant_id=tenant_id,
                       error=str(exc), error_type=type(exc).__name__)
        return []


@dataclass(frozen=True)
class StoppedSchedule:
    """One line of a mail: a schedule still stopped when the mail goes."""

    schedule_id: str
    label: str
    failed_runs: int
    owner: str = ""


def _take(redis: Any, tenant_id: str, principal_id: str) -> List[str]:
    """The person's queued schedule ids, taken off the queue in one step."""
    queue = f"{QUEUE_PREFIX}{tenant_id}:{principal_id}"
    pipe = redis.pipeline(transaction=True)
    pipe.lrange(queue, 0, -1)
    pipe.delete(queue)
    pipe.srem(WAITING_KEY, f"{tenant_id}{_SEPARATOR}{principal_id}")
    ids, _, _ = pipe.execute()
    return list(dict.fromkeys(_text(i) for i in ids or []))


def _put_back(redis: Any, tenant_id: str, principal_id: str, schedule_ids: Sequence[str]) -> None:
    if schedule_ids:
        redis.rpush(f"{QUEUE_PREFIX}{tenant_id}:{principal_id}", *schedule_ids)
        redis.sadd(WAITING_KEY, f"{tenant_id}{_SEPARATOR}{principal_id}")


def _still_stopped(tenant_id: str, schedule_ids: Iterable[str], storage: Any) -> List[StoppedSchedule]:
    found: List[StoppedSchedule] = []
    for schedule_id in schedule_ids:
        schedule = storage.retrieve_schedule(schedule_id, decrypt_sensitive=False, tenant_id=tenant_id)
        if schedule is None or schedule.status != ScheduleStatus.FAILED:
            continue
        label = schedule.name or f"{schedule.command_type} schedule {schedule.schedule_id[:8]}"
        found.append(StoppedSchedule(schedule.schedule_id, label, schedule.consecutive_failures,
                                     schedule.created_by or ""))
    return found


def _app_url() -> str:
    from motet.core.config import get_config

    return str(get_config().keycloak_app_url or "").rstrip("/")


def compose_mail(tenant_id: str, stopped: Sequence[StoppedSchedule], *, owner: bool,
                 app_url: str) -> Tuple[str, str]:
    """The subject and body of one person's mail: names, failed runs and a link; never an error."""
    count = len(stopped)
    subject = (f"A schedule in {tenant_id} stopped" if count == 1
               else f"{count} schedules in {tenant_id} stopped")
    runs = lambda n: f"{n} failed run{'s' if n != 1 else ''} in a row"  # noqa: E731
    lines = [f"- {s.label} ({runs(s.failed_runs)})" for s in stopped]
    it, they = ("it", "It does") if count == 1 else ("them", "They do")
    if owner:
        intro = (f"{'This schedule' if count == 1 else 'These schedules'} of yours in {tenant_id} stopped "
                 "after failed runs:")
        where = f"{app_url}/chat/{tenant_id}" if app_url else ""
        how = f"See why and resume {it} in Chat Explorer, under Automations"
    else:
        intro = (f"{'This schedule' if count == 1 else 'These schedules'} in {tenant_id} stopped after failed runs. "
                 "You get this as an admin of the organization: they belong to a bundle, or to someone Motet "
                 "has no address for.")
        where = f"{app_url}/manage/{tenant_id}/automations/schedules" if app_url else ""
        how = f"See why and resume {it} in Manage, under Automations > Schedules"
    body = "\n".join([
        intro, "", *lines, "",
        f"{they} not run again until someone resumes {it}.",
        f"{how}: {where}" if where else f"{how}.",
        "",
    ])
    return subject, body


def _mail_settings(address: str) -> Any:
    from motet.core.observability.alert_mail import MailSettings

    return MailSettings.for_recipients(os.environ, [address])


def _send(settings: Any, subject: str, body: str) -> None:
    from motet.core.observability.alert_mail import send_alert

    send_alert(settings, subject, body)


def _refused_for_good(exc: BaseException) -> bool:
    """True when the mail server refused every address with a permanent (5xx) answer: sending again cannot help."""
    if not isinstance(exc, smtplib.SMTPRecipientsRefused):
        return False
    codes = [answer[0] for answer in exc.recipients.values() if isinstance(answer, tuple) and answer]
    return bool(codes) and all(isinstance(code, int) and code >= 500 for code in codes)


def mail_due(*, redis: Any = None, directory: Any = None, storage: Any = None, now: Optional[float] = None,
             send: Any = None, settings_for: Any = None, app_url: Optional[str] = None) -> Dict[str, Any]:
    """Mail each waiting person whose last mail is over ``MAIL_GAP_SECONDS`` old; the pass's counts."""
    redis = redis if redis is not None else _platform_valkey()
    counts: Dict[str, int] = {"mailed": 0, "schedules": 0, "waiting": 0, "dropped": 0, "failed": 0}
    waiting = [_text(m) for m in (redis.smembers(WAITING_KEY) or ())]
    if not waiting:
        return {"status": "ok", **counts}
    directory = directory if directory is not None else _directory()
    if storage is None:
        from .storage import ScheduleStorage

        storage = ScheduleStorage()
    send = send or _send
    settings_for = settings_for or _mail_settings
    app_url = _app_url() if app_url is None else app_url
    for member in sorted(waiting)[:MAX_PER_PASS]:
        tenant_id, _, principal_id = member.partition(_SEPARATOR)
        if redis.exists(f"{MAILED_PREFIX}{tenant_id}:{principal_id}"):
            counts["waiting"] += 1
            continue
        schedule_ids = _take(redis, tenant_id, principal_id)
        if not schedule_ids:
            continue
        entry = directory.lookup([tenant_id], [principal_id]).get(principal_id) if directory is not None else None
        settings = settings_for(entry.email) if entry is not None and entry.email else None
        if settings is None:
            counts["dropped"] += len(schedule_ids)
            logger.warning("schedule_stop_mail_dropped", tenant_id=tenant_id, principal_id=principal_id,
                           schedules=len(schedule_ids),
                           reason="no address" if entry is None or not entry.email else "no mail server")
            continue
        stopped = _still_stopped(tenant_id, schedule_ids, storage)
        if not stopped:
            continue
        owner = all(item.owner == principal_id for item in stopped)
        subject, body = compose_mail(tenant_id, stopped, owner=owner, app_url=app_url)
        try:
            send(settings, subject, body)
        except Exception as exc:
            if _refused_for_good(exc):
                counts["dropped"] += len(stopped)
                logger.warning("schedule_stop_mail_dropped", tenant_id=tenant_id, principal_id=principal_id,
                               schedules=len(stopped), reason="address refused", error=str(exc))
                continue
            counts["failed"] += 1
            _put_back(redis, tenant_id, principal_id, schedule_ids)
            logger.error("schedule_stop_mail_failed", tenant_id=tenant_id, principal_id=principal_id,
                         schedules=len(stopped), error=str(exc), error_type=type(exc).__name__)
            continue
        redis.set(f"{MAILED_PREFIX}{tenant_id}:{principal_id}", f"{(now or time.time()):.0f}", ex=MAIL_GAP_SECONDS)
        counts["mailed"] += 1
        counts["schedules"] += len(stopped)
    counts["waiting"] += max(0, len(waiting) - MAX_PER_PASS)
    return {"status": "ok", **counts}


__all__ = [
    "MAIL_GAP_SECONDS",
    "StoppedSchedule",
    "announce_stop",
    "compose_mail",
    "mail_due",
    "mail_recipients",
]
