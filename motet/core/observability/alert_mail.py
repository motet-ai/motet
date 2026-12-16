#!/usr/bin/env python3
"""
Motet - Alert Mail: the operator's alert list, by email

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    Sends the hosted service's alerts to a fixed list of addresses: the
    platform alerts process on the main host (``platform_alerts``) and the
    host check on every OVH host (``/usr/local/sbin/motet-alert``, this file
    copied there by the deployer) both mail through it. The list
    (``MOTET_ALERT_EMAILS``) and the mail server (``MOTET_SMTP_*``, the one
    Keycloak sends invitations through) are read from the process's own
    environment or the stack's ``.env``, never from Postgres, Keycloak or
    Valkey, so an alert still goes out while those are down.

    ``MailSettings.for_recipients`` is the same mail server for other
    addresses: the platform workers mail people about their stopped
    schedules through it (``scheduling.stop_notices``).

    ``AlertBook`` turns what a check saw into mail: one message when a
    condition opens, a reminder every ``REPEAT_SECONDS`` (6 hours) while it
    stays open, and one when it clears, which is once it has gone unseen for
    ``CLEAR_AFTER_SECONDS`` (10 minutes). A condition is a stable key and a
    one-line description; the book is a JSON file, so a restart neither
    repeats nor forgets an open condition. A message that could not be sent
    is sent again on the next pass.

Dependencies:
    - The standard library only (smtplib, email, json): the hosts run this
      file with their system Python, without Motet installed

Usage:
    settings = MailSettings.from_env(os.environ)
    book = AlertBook(Path("/var/lib/motet-alerts/state.json"))
    for notice in book.observe({"platform_health": "platform down"}, now=time.time()):
        send_alert(settings, notice.subject(source), notice.body(source))
        book.sent(notice, now=time.time())
    book.save()

    # On a host: one "key<TAB>description" line per open problem on stdin
    printf 'disk:/\tdisk / at 91%%\n' | motet-alert --env-file /opt/imf/.env \
        --state /var/lib/motet/alert-state.json --source ns123.ip-1-2-3.us
    motet-alert --env-file /opt/imf/.env --source ns123 --test   # one test message to the list

Notes:
    - Valid on Python 3.10 and later: Ubuntu 24.04's system Python runs it on
      the hosts (``tests/unit/observability/test_alert_mail.py`` parses it
      for 3.10).
    - No list or no mail server means no mail: ``MailSettings.from_env``
      returns None and the callers only log.
    - Values in the stack's ``.env`` are written for Compose, which reads
      ``$$`` as ``$``; ``read_env_file`` does the same.
"""

from __future__ import annotations

import argparse
import json
import os
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

REPEAT_SECONDS = 6 * 3600
CLEAR_AFTER_SECONDS = 600
SMTP_TIMEOUT_SECONDS = 30

OPENED = "opened"
STILL_OPEN = "still open"
CLEARED = "cleared"


@dataclass(frozen=True)
class MailSettings:
    """The mail server and the addresses every alert goes to."""

    host: str
    port: int
    sender: str
    recipients: tuple
    user: str = ""
    password: str = ""
    starttls: bool = False
    use_ssl: bool = False

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> Optional["MailSettings"]:
        """The settings from ``MOTET_ALERT_EMAILS`` and ``MOTET_SMTP_*``; None without a list or a mail server."""
        recipients = tuple(a.strip() for a in (environ.get("MOTET_ALERT_EMAILS") or "").split(",") if a.strip())
        return cls.for_recipients(environ, recipients) if recipients else None

    @classmethod
    def for_recipients(cls, environ: Mapping[str, str], recipients: Iterable[str]) -> Optional["MailSettings"]:
        """The ``MOTET_SMTP_*`` mail server, sending to ``recipients``; None without a mail server."""
        host = (environ.get("MOTET_SMTP_HOST") or "").strip()
        if not host:
            return None
        sender = (environ.get("MOTET_SMTP_FROM") or "").strip()
        if not sender:
            raise ValueError("MOTET_SMTP_FROM is needed to send mail")
        recipients = tuple(recipients)
        return cls(
            host=host,
            port=int(environ.get("MOTET_SMTP_PORT") or 587),
            sender=sender,
            recipients=recipients,
            user=environ.get("MOTET_SMTP_USER") or "",
            password=environ.get("MOTET_SMTP_PASSWORD") or "",
            starttls=_truthy(environ.get("MOTET_SMTP_STARTTLS")),
            use_ssl=_truthy(environ.get("MOTET_SMTP_SSL")),
        )


def _truthy(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes")


def read_env_file(path: Path) -> Dict[str, str]:
    """``KEY=VALUE`` lines of a Compose ``.env`` file (``$$`` read as ``$``, surrounding quotes dropped)."""
    out: Dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value.replace("$$", "$")
    return out


def send_alert(settings: MailSettings, subject: str, body: str) -> None:
    """One message to every address on the list; raises ``OSError`` or ``smtplib.SMTPException`` when it was not sent.

    The same call sends any other mail of the platform's: ``MailSettings.for_recipients`` names its addresses.
    """
    message = EmailMessage()
    message["From"] = settings.sender
    message["To"] = ", ".join(settings.recipients)
    message["Subject"] = subject
    message.set_content(body)
    context = ssl.create_default_context()
    if settings.use_ssl:
        server: smtplib.SMTP = smtplib.SMTP_SSL(settings.host, settings.port, timeout=SMTP_TIMEOUT_SECONDS,
                                                context=context)
    else:
        server = smtplib.SMTP(settings.host, settings.port, timeout=SMTP_TIMEOUT_SECONDS)
    with server:
        if settings.starttls and not settings.use_ssl:
            server.starttls(context=context)
        if settings.user:
            server.login(settings.user, settings.password)
        server.send_message(message)


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


@dataclass(frozen=True)
class Notice:
    """One message the book wants sent: a condition that opened, is still open, or cleared."""

    key: str
    kind: str
    text: str
    opened_at: float

    def subject(self, source: str) -> str:
        return f"[{source}] {self.kind}: {self.text}"[:200]

    def body(self, source: str) -> str:
        lines = [self.text, "", f"Where: {source}", f"Since: {_when(self.opened_at)}"]
        if self.kind == CLEARED:
            lines.append(f"Cleared after {int((time.time() - self.opened_at) // 60)} minutes.")
        elif self.kind == STILL_OPEN:
            lines.append(f"Still open; the next reminder in {REPEAT_SECONDS // 3600} hours unless it clears.")
        lines += ["", f"Condition: {self.key}"]
        return "\n".join(lines) + "\n"


class AlertBook:
    """Open conditions and when each was last mailed, kept in a JSON file."""

    def __init__(self, path: Path, *, clear_after: float = CLEAR_AFTER_SECONDS,
                 repeat_after: float = REPEAT_SECONDS) -> None:
        self.path = path
        self.clear_after = clear_after
        self.repeat_after = repeat_after
        self.conditions: Dict[str, Dict[str, Any]] = {}
        self.extra: Dict[str, Any] = {}
        if path.exists():
            data = json.loads(path.read_text() or "{}")
            self.conditions = dict(data.get("conditions") or {})
            self.extra = dict(data.get("extra") or {})

    def observe(self, seen: Mapping[str, str], *, now: float, hold: bool = False) -> List[Notice]:
        """What to send after a check saw ``seen`` (key to description); ``hold`` keeps unseen ones open."""
        notices: List[Notice] = []
        for key, text in seen.items():
            row = self.conditions.get(key)
            if row is None:
                row = self.conditions[key] = {"opened_at": now, "notified_at": None}
            row["last_seen"] = now
            row["text"] = text
            row.pop("clearing", None)
            notified = row.get("notified_at")
            if notified is None:
                notices.append(Notice(key, OPENED, text, float(row["opened_at"])))
            elif now - float(notified) >= self.repeat_after:
                notices.append(Notice(key, STILL_OPEN, text, float(row["opened_at"])))
        if hold:
            return notices
        for key, row in list(self.conditions.items()):
            if key in seen or now - float(row["last_seen"]) < self.clear_after:
                continue
            if row.get("notified_at") is None:
                del self.conditions[key]  # never mailed as open: nothing to clear
                continue
            row["clearing"] = True
            notices.append(Notice(key, CLEARED, str(row["text"]), float(row["opened_at"])))
        return notices

    def sent(self, notice: Notice, *, now: float) -> None:
        """Record that ``notice`` went out."""
        if notice.kind == CLEARED:
            self.conditions.pop(notice.key, None)
        elif notice.key in self.conditions:
            self.conditions[notice.key]["notified_at"] = now

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"conditions": self.conditions, "extra": self.extra}, sort_keys=True))
        os.replace(tmp, self.path)


def deliver(book: AlertBook, notices: Iterable[Notice], settings: MailSettings, source: str) -> List[str]:
    """Send each notice and record the ones that went out; the errors of those that did not."""
    errors: List[str] = []
    for notice in notices:
        try:
            send_alert(settings, notice.subject(source), notice.body(source))
        except (OSError, smtplib.SMTPException) as exc:
            errors.append(f"{notice.key}: {type(exc).__name__}: {exc}")
            continue
        book.sent(notice, now=time.time())
    return errors


def _read_problems(lines: Iterable[str]) -> Dict[str, str]:
    seen: Dict[str, str] = {}
    for line in lines:
        line = line.rstrip("\n")
        if not line.strip():
            continue
        key, _, text = line.partition("\t")
        seen[key.strip()] = (text or key).strip()
    return seen


def main(argv: Optional[List[str]] = None) -> int:
    """``motet-alert``: mail the problems on stdin (``key<TAB>description`` lines) to the stack's alert list."""
    parser = argparse.ArgumentParser(prog="motet-alert", description=main.__doc__)
    parser.add_argument("--env-file", default="/opt/imf/.env", help="The stack's .env (MOTET_ALERT_EMAILS, MOTET_SMTP_*)")
    parser.add_argument("--state", default="/var/lib/motet/alert-state.json", help="Where open conditions are kept")
    parser.add_argument("--source", required=True, help="This host's name, in every subject")
    parser.add_argument("--test", action="store_true", help="Send one test message to the list and exit")
    args = parser.parse_args(argv)
    env_file = Path(args.env_file)
    settings = MailSettings.from_env(read_env_file(env_file)) if env_file.is_file() else None
    if settings is None:
        print(f"motet-alert: no alert list or mail server in {env_file}; nothing sent", file=sys.stderr)
        return 1 if args.test else 0
    if args.test:
        try:
            send_alert(settings, f"[{args.source}] test: alerts reach this list",
                       f"A test alert from {args.source} at {_when(time.time())}.\n")
        except (OSError, smtplib.SMTPException) as exc:
            print(f"motet-alert: test not sent: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        print(f"motet-alert: test sent to {', '.join(settings.recipients)}")
        return 0
    book = AlertBook(Path(args.state))
    errors = deliver(book, book.observe(_read_problems(sys.stdin), now=time.time()), settings, args.source)
    book.save()
    for error in errors:
        print(f"motet-alert: not sent: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
