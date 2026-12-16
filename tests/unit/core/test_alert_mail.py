"""
Motet - Alert Mail Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    The alert list and mail server come from the environment or the stack's
    ``.env`` (Compose's ``$$`` read as ``$``); a condition is mailed when it
    opens, reminded every 6 hours, and mailed once when it has gone unseen
    for 10 minutes; a message not sent is sent on the next pass; the host
    command reads ``key<TAB>description`` lines and keeps its book in a
    file; the module stays valid for the hosts' system Python.

Dependencies:
    - motet.core.observability.alert_mail
    - smtplib (replaced by a recorder)

Usage:
    pytest tests/unit/core/test_alert_mail.py -q
"""

from __future__ import annotations

import ast
import io
import smtplib
from pathlib import Path
from typing import Any, List

import pytest

from motet.core.observability import alert_mail
from motet.core.observability.alert_mail import (
    CLEARED, OPENED, STILL_OPEN, AlertBook, MailSettings, read_env_file,
)

ENV = {
    "MOTET_ALERT_EMAILS": "ops@example.test, oncall@example.test",
    "MOTET_SMTP_HOST": "mail.example.test",
    "MOTET_SMTP_PORT": "2525",
    "MOTET_SMTP_FROM": "alerts@example.test",
    "MOTET_SMTP_USER": "sender",
    "MOTET_SMTP_PASSWORD": "pa$word",
    "MOTET_SMTP_STARTTLS": "true",
}


class _Server:
    sent: List[Any] = []
    fail = False

    def __init__(self, host: str, port: int, timeout: float = 0, context: Any = None) -> None:
        self.calls: List[str] = [f"connect {host}:{port}"]

    def __enter__(self) -> "_Server":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def starttls(self, context: Any = None) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(f"login {user}:{password}")

    def send_message(self, message: Any) -> None:
        if _Server.fail:
            raise smtplib.SMTPServerDisconnected("gone")
        _Server.sent.append((self.calls, message))


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> type:
    _Server.sent, _Server.fail = [], False
    monkeypatch.setattr(alert_mail.smtplib, "SMTP", _Server)
    monkeypatch.setattr(alert_mail.smtplib, "SMTP_SSL", _Server)
    return _Server


def test_settings_need_a_list_and_a_server() -> None:
    settings = MailSettings.from_env(ENV)
    assert settings is not None
    assert settings.recipients == ("ops@example.test", "oncall@example.test")
    assert (settings.port, settings.starttls, settings.use_ssl) == (2525, True, False)
    assert MailSettings.from_env({**ENV, "MOTET_ALERT_EMAILS": " , "}) is None
    assert MailSettings.from_env({**ENV, "MOTET_SMTP_HOST": ""}) is None
    with pytest.raises(ValueError):
        MailSettings.from_env({**ENV, "MOTET_SMTP_FROM": ""})


def test_the_env_file_is_read_as_compose_reads_it(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text('# stack\nMOTET_SMTP_PASSWORD=pa$$word\nMOTET_SMTP_FROM="alerts@example.test"\n\nNOT A LINE\n')
    assert read_env_file(path) == {"MOTET_SMTP_PASSWORD": "pa$word", "MOTET_SMTP_FROM": "alerts@example.test"}


def test_a_message_goes_to_the_whole_list_through_the_server(server: type) -> None:
    alert_mail.send_alert(MailSettings.from_env(ENV), "[stack] opened: x", "body")
    calls, message = server.sent[0]
    assert calls == ["connect mail.example.test:2525", "starttls", "login sender:pa$word"]
    assert message["To"] == "ops@example.test, oncall@example.test"
    assert message["From"] == "alerts@example.test"


def test_a_condition_opens_reminds_and_clears(tmp_path: Path) -> None:
    book = AlertBook(tmp_path / "state.json", clear_after=600, repeat_after=3600)
    [notice] = book.observe({"disk:/": "disk / at 91%"}, now=1000)
    assert (notice.kind, notice.text) == (OPENED, "disk / at 91%")
    book.sent(notice, now=1000)
    assert book.observe({"disk:/": "disk / at 92%"}, now=2000) == []  # open, mailed, not yet due again
    [again] = book.observe({"disk:/": "disk / at 93%"}, now=4700)
    assert (again.kind, again.text) == (STILL_OPEN, "disk / at 93%")
    book.sent(again, now=4700)
    assert book.observe({}, now=4900) == []  # unseen for less than clear_after
    [cleared] = book.observe({}, now=5400)
    assert cleared.kind == CLEARED and "Cleared after" in cleared.body("host")
    book.sent(cleared, now=5400)
    assert book.conditions == {}


def test_an_unsent_message_is_sent_on_the_next_pass(tmp_path: Path) -> None:
    book = AlertBook(tmp_path / "state.json")
    assert [n.kind for n in book.observe({"a": "x"}, now=0)] == [OPENED]
    assert [n.kind for n in book.observe({"a": "x"}, now=30)] == [OPENED]  # never sent: again
    # A condition never mailed as open clears silently.
    assert book.observe({}, now=10_000) == [] and book.conditions == {}


def test_hold_keeps_unseen_conditions_open(tmp_path: Path) -> None:
    book = AlertBook(tmp_path / "state.json", clear_after=10)
    book.sent(book.observe({"a": "x"}, now=0)[0], now=0)
    assert [n.key for n in book.observe({"v": "valkey"}, now=100, hold=True)] == ["v"]
    assert "a" in book.conditions


def test_the_book_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    book = AlertBook(path)
    book.sent(book.observe({"a": "x"}, now=0)[0], now=0)
    book.extra["alarm_counts"] = {"ingest_lagging": {"audit": 2}}
    book.save()
    again = AlertBook(path)
    assert again.observe({"a": "x"}, now=60) == []
    assert again.extra == {"alarm_counts": {"ingest_lagging": {"audit": 2}}}


def test_the_host_command_mails_what_its_check_found(tmp_path: Path, server: type,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(f"{k}={v.replace('$', '$$')}" for k, v in ENV.items()) + "\n")
    state = tmp_path / "alert-state.json"
    args = ["--env-file", str(env_file), "--state", str(state), "--source", "ns1"]
    monkeypatch.setattr("sys.stdin", io.StringIO("raid\traid degraded: md2\nmesh:10.0.0.3\tmesh peer 10.0.0.3 silent\n"))
    assert alert_mail.main(args) == 0
    assert sorted(m["Subject"] for _, m in server.sent) == [
        "[ns1] opened: mesh peer 10.0.0.3 silent", "[ns1] opened: raid degraded: md2"]
    assert server.sent[0][0][-1] == "login sender:pa$word"

    server.fail = True
    monkeypatch.setattr("sys.stdin", io.StringIO("disk:/\tdisk / at 91%\n"))
    assert alert_mail.main(args) == 1  # not sent: the next check sends it
    assert AlertBook(state).conditions["disk:/"]["notified_at"] is None


def test_the_host_command_without_a_list_sends_nothing(tmp_path: Path, server: type) -> None:
    assert alert_mail.main(["--env-file", str(tmp_path / "missing"), "--source", "ns1"]) == 0
    assert alert_mail.main(["--env-file", str(tmp_path / "missing"), "--source", "ns1", "--test"]) == 1
    assert server.sent == []


def test_the_module_runs_on_the_hosts_python() -> None:
    source = Path(alert_mail.__file__).read_text()
    ast.parse(source, feature_version=(3, 10))
    imports = {n.names[0].name.split(".")[0] for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Import)}
    imports |= {n.module.split(".")[0] for n in ast.walk(ast.parse(source))
                if isinstance(n, ast.ImportFrom) and n.module}
    assert not imports & {"motet", "structlog", "pydantic", "redis"}
