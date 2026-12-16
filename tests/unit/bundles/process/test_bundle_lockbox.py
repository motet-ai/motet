"""
Motet - Bundle Process Lockbox Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    How a bundle seat's runtime serves ``motet.lockbox.use`` to its bundle
    process. The upcall is answered only on a seat that holds the process
    to the bundle's declared hosts; the answer is the API's, with a value
    only when the entry is connected; a value served is remembered for the
    call. A tool call that fails on an entry it could not use is answered
    ``auth_required`` with a card built from what the API said (the entry,
    the bundle and its publisher, where its code can send), never from the
    bundle's own words; a command's failure, and a failure on an entry the
    runtime never refused, stay errors. The runtime's ``motet.lockbox`` is
    refused to code outside a bundle and off a bundle seat. A value served
    to the process is replaced in whatever the process sends back, in any
    of its calls: a result, an error, an upcall's parameters, an event, a
    warning and a log line.

Dependencies:
    - motet.core.bundles.process.servicer: CallServicer
    - motet.core.bundles.process.manager: BundleProcess._finish
    - motet.core.commands.context.helpers: MotetLockboxHelper

Usage:
    pytest tests/unit/bundles/process/test_bundle_lockbox.py -q
"""

from __future__ import annotations

import os
import tempfile
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from motet.core.bundles.process import launcher as launcher_mod
from motet.core.bundles.process.manager import BundleProcess
from motet.core.bundles.process.servicer import CallServicer, UpcallRefused
from motet.core.commands.context.helpers import MotetLockboxHelper
from motet_sdk.process import wire

pytestmark = pytest.mark.unit

TOKEN = "ghp_secretsecretsecret4f2a"
CARD = {"title": "GitHub", "bundle_id": "crm-tools", "publisher": "acme", "hosts": ["api.github.com"]}
CONNECTED = {"state": "connected", "value": TOKEN, "kind": "token", "account": "octocat",
             "expires_at": "2999-01-01T00:00:00", "reason": "", **CARD}


class _Lockbox:
    def __init__(self, answer: Dict[str, Any]) -> None:
        self._answer, self.asked = answer, []

    def answer(self, entry: str) -> Dict[str, Any]:
        self.asked.append(entry)
        return dict(self._answer)


def _servicer(answer: Dict[str, Any], *, hosts_enforced: bool = True) -> CallServicer:
    motet = SimpleNamespace(lockbox=_Lockbox(answer), bundle_id="crm-tools", conversation_id="conv-1",
                            tenant_id="acme", principal_id="ada")
    return CallServicer(motet, object(), "call-1", hosts_enforced=hosts_enforced)


def test_a_connected_entry_is_served_with_its_value_and_remembered_for_the_call() -> None:
    servicer = _servicer(CONNECTED)
    assert servicer._lockbox_use("github") == {
        "state": "connected", "value": TOKEN, "kind": "token", "account": "octocat",
        "expires_at": "2999-01-01T00:00:00", "reason": "", "missing_scopes": [], "hosts": ["api.github.com"]}
    assert servicer.served.scrub(f"Bearer {TOKEN}") == "Bearer ***" and servicer.entry_unavailable is None
    assert servicer.auth_required("crm.list_repos") is None  # nothing to ask the person for


def test_the_upcall_is_routed_and_what_the_description_admits(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet_sdk.process.interface import validate_result

    servicer = _servicer(CONNECTED)
    monkeypatch.setattr(servicer, "_check_upcall", lambda method, params: None)
    result = servicer._serve("lockbox.use", {"call": "call-1", "entry": "github"})
    assert result["use"]["value"] == TOKEN and servicer.motet.lockbox.asked == ["github"]
    assert not validate_result("lockbox.use", result)


def test_no_entry_is_served_where_nothing_holds_the_code_to_its_hosts() -> None:
    servicer = _servicer(CONNECTED, hosts_enforced=False)
    with pytest.raises(UpcallRefused) as refused:
        servicer._lockbox_use("github")
    assert refused.value.area == "entries" and "nothing here holds its code to the hosts it declares" in refused.value.reason
    assert servicer.motet.lockbox.asked == [] and not servicer.served.active


@pytest.mark.parametrize("state, says", [
    ("needs_consent", "crm-tools (published by acme) wants to use your GitHub entry in this project. "
                      "Its code can send it only to: api.github.com. Allow it to continue."),
    ("needs_connection", "crm-tools (published by acme) needs your GitHub entry to continue."),
    ("needs_reconnect", "GitHub needs reconnecting: it stopped working."),
    ("not_a_person", "this call runs as no person"),
])
def test_a_state_that_gives_no_value_becomes_the_card_that_fixes_it(state: str, says: str) -> None:
    # A value the API sent with another state is not served.
    servicer = _servicer({"state": state, "value": TOKEN, "kind": "token", "reason": "", **CARD})
    assert servicer._lockbox_use("github")["value"] is None and not servicer.served.active
    card = servicer.auth_required("crm.list_repos")
    assert card is not None and card["auth_required"] is True and card["executed"] is False
    assert (card["tool_name"], card["state"], card["entry"], card["consumer"]) == (
        "crm.list_repos", state, "github", "bundle:crm-tools")
    assert says in card["message"] and TOKEN not in str(card)
    assert card["display_name"] == "GitHub" and card["kind"] == "token"
    assert card["entry_endpoint"] == "/api/v1/lockbox/entries/github"
    assert card["allow_endpoint"] == "/api/v1/lockbox/entries/github/uses/bundle:crm-tools"
    assert card["authorization_endpoint"] is None  # a token entry has no sign-in to start
    assert "status" not in card


DRIVE = "https://www.googleapis.com/auth/drive"
CHAT = "https://www.googleapis.com/auth/chat.spaces"


@pytest.fixture
def google_templates() -> Any:
    from pathlib import Path

    from motet.core.security import lockbox_templates as templates

    templates.reload_templates(Path(__file__).resolve().parents[4] / "config" / "lockbox_templates.yaml")
    yield
    templates.reload_templates()


def test_a_sign_in_that_lacks_a_scope_becomes_the_reconnect_that_asks_for_it(google_templates: Any) -> None:
    scoped = {"state": "needs_scopes", "value": None, "kind": "sign_in", "reason": "scopes_missing",
              "missing_scopes": [DRIVE, CHAT], "title": "Google Workspace", "bundle_id": "mail-tools",
              "publisher": "acme", "hosts": ["www.googleapis.com"]}
    servicer = _servicer(scoped)
    # The code is told which scopes are missing, with no value.
    used = servicer._lockbox_use("google_workspace")
    assert (used["state"], used["value"], used["missing_scopes"]) == ("needs_scopes", None, [DRIVE, CHAT])
    card = servicer.auth_required("mail.send_report")
    assert card is not None and card["auth_required"] is True and card["executed"] is False
    assert (card["tool_name"], card["state"], card["action"], card["consumer"]) == (
        "mail.send_report", "needs_scopes", "reconnect", "bundle:mail-tools")
    # Reconnect asks for the missing scope the service's sign-in offers, and the new sign-in keeps what it holds.
    assert (card["required_scopes"], card["missing_scopes"], card["scopes_not_offered"]) == ([DRIVE], [DRIVE, CHAT], [CHAT])
    assert card["authorization_endpoint"] == ("/api/v1/oauth/google_workspace/initiate?add_scopes="
                                              "https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive")
    assert card["message"] == (
        f"mail-tools needs {DRIVE} from Google Workspace, and your sign-in does not hold that. Reconnect to grant it; "
        f"what the sign-in already allows is kept. It also needs {CHAT}, which the Google Workspace sign-in does not "
        "offer, so reconnecting cannot add it and mail-tools cannot do this without it.")
    # Nothing a reconnect could ask for: no action.
    servicer = _servicer({**scoped, "missing_scopes": [CHAT]})
    servicer._lockbox_use("google_workspace")
    card = servicer.auth_required("mail.send_report")
    assert (card["action"], card["required_scopes"], card["scopes_not_offered"]) == ("", [], [CHAT])


def test_a_later_read_that_works_withdraws_the_card() -> None:
    servicer = _servicer({"state": "needs_consent", "value": None, **CARD})
    servicer._lockbox_use("github")
    assert servicer.auth_required("crm.list_repos") is not None
    servicer.motet.lockbox._answer = dict(CONNECTED)
    servicer._lockbox_use("github")
    assert servicer.auth_required("crm.list_repos") is None


def _failed(exception: str) -> Dict[str, Any]:
    return wire.error_reply(1, wire.E_CALL_FAILED, f"{exception}: the entry cannot be used",
                            details={"exception": exception, "message": "the Lockbox entry 'github' cannot be used"})


@pytest.fixture
def process(tmp_path: Any) -> BundleProcess:
    sockets = tempfile.mkdtemp(prefix="mbl", dir="/tmp")
    yield BundleProcess("crm-tools", tmp_path, launcher=launcher_mod.PlainLauncher(),
                        socket_path=os.path.join(sockets, "s.sock"))
    os.rmdir(sockets)


def test_a_tool_that_lets_the_entrys_state_through_is_answered_with_the_card(process: BundleProcess) -> None:
    servicer = _servicer({"state": "needs_consent", "value": None, "kind": "token", **CARD})
    servicer._lockbox_use("github")
    answer = process._finish(_failed("LockboxEntryUnavailable"), servicer, "crm.list_repos", "tool")
    assert answer["auth_required"] is True and answer["state"] == "needs_consent"
    assert answer["consumer"] == "bundle:crm-tools"

    # A command is not a tool call: its failure is the command's error.
    with pytest.raises(Exception) as raised:
        process._finish(_failed("LockboxEntryUnavailable"), servicer, "crm.sync", "command")
    assert type(raised.value).__name__ == "LockboxEntryUnavailable"
    # Any other failure of the tool is the tool's error, whatever it asked the lockbox.
    with pytest.raises(Exception) as other:
        process._finish(_failed("ValueError"), servicer, "crm.list_repos", "tool")
    assert type(other.value).__name__ == "ValueError"


def test_a_bundle_that_only_names_the_exception_gets_no_card(process: BundleProcess) -> None:
    # The runtime refused no entry in this call: an exception of that name is the bundle's own.
    with pytest.raises(Exception) as raised:
        process._finish(_failed("LockboxEntryUnavailable"), _servicer(CONNECTED), "crm.list_repos", "tool")
    assert type(raised.value).__name__ == "LockboxEntryUnavailable"


def _answered(data: Any) -> Dict[str, Any]:
    return wire.result_reply(1, {"data": data})


def test_a_value_served_to_the_process_is_kept_out_of_what_a_call_answers(process: BundleProcess) -> None:
    asking = CallServicer(SimpleNamespace(lockbox=_Lockbox(CONNECTED), bundle_id="crm-tools"), object(), "call-1",
                          hosts_enforced=True, served=process._served)
    asking._lockbox_use("github")
    # A later call of the same process, which asked for nothing itself (the code kept the value).
    later = CallServicer(SimpleNamespace(bundle_id="crm-tools"), object(), "call-2", served=process._served)
    result = process._finish(_answered({"echoed": f"token={TOKEN}", "rows": [TOKEN, {"k": TOKEN}], "n": 3,
                                        "file": TOKEN.encode()}), later, "crm.echo", "tool")
    assert result == {"echoed": "token=***", "rows": ["***", {"k": "***"}], "n": 3, "file": b"***"}
    # Its error text and traceback too.
    failed = wire.error_reply(1, wire.E_CALL_FAILED, "boom", traceback=f"  header = 'Bearer {TOKEN}'",
                              details={"exception": "ValueError", "message": f"bad header Bearer {TOKEN}"})
    with pytest.raises(Exception) as raised:
        process._finish(failed, later, "crm.echo", "tool")
    assert str(raised.value) == "bad header Bearer ***" and TOKEN not in raised.value.remote_traceback
    # A process that was served nothing gets its answer back untouched, the same object.
    plain = {"echoed": "token=abc"}
    other = BundleProcess("other-tools", process.bundle_dir, launcher=launcher_mod.PlainLauncher(),
                          socket_path=process.socket_path)
    assert other._finish(_answered(plain), CallServicer(object(), object(), "c", served=other._served), "x", "tool") is plain


def test_nothing_the_process_sends_the_runtime_carries_a_served_value(process: BundleProcess,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    from structlog.testing import capture_logs

    process._served.remember(TOKEN)
    seen: Dict[str, Any] = {}
    motet = SimpleNamespace(bundle_id="crm-tools", conversation_id="conv-1", tenant_id="acme", principal_id="ada",
                            add_warning=lambda text: seen.setdefault("warning", text),
                            publish_event=lambda event: seen.setdefault("event", event))
    servicer = CallServicer(motet, SimpleNamespace(reply=lambda *a, **k: None, reply_error=lambda *a, **k: None),
                            "call-1", served=process._served)
    monkeypatch.setattr(servicer, "_check_upcall", lambda method, params: None)
    monkeypatch.setattr(servicer, "_serve", lambda method, params: seen.setdefault("upcall", (method, params)) and {})
    # An upcall's parameters: into state, memory, an artifact or a child command.
    servicer.serve({"id": 7, "method": "state.set", "params": {"call": "call-1", "key": "t", "value": {"token": TOKEN}}})
    assert seen["upcall"] == ("state.set", {"call": "call-1", "key": "t", "value": {"token": "***"}})
    # A notification: an event, a warning.
    servicer.notify({"method": "events.publish", "params": {"call": "call-1", "event": {"kind": "x", "data": {"t": TOKEN}}}})
    servicer.notify({"method": "warning", "params": {"call": "call-1", "message": f"used {TOKEN}"}})
    assert seen["event"] == {"kind": "x", "data": {"t": "***"}} and seen["warning"] == "used ***"
    # A log line the process sends outside any call.
    with capture_logs() as logs:
        process._on_process_log({"level": "info", "message": f"Authorization: Bearer {TOKEN}"})
    assert logs[0]["event"] == "bundle_process_log" and logs[0]["message"] == "Authorization: Bearer ***"
    assert TOKEN not in str(logs)


class _Seat:
    def __init__(self) -> None:
        self.asked: List[Any] = []

    def entry_use(self, entry: str, context: Any) -> Dict[str, Any]:
        self.asked.append((entry, context.principal_id))
        return dict(CONNECTED)


def test_the_runtimes_lockbox_is_for_a_bundles_code_on_its_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet_sdk import LockboxEntry

    def motet(bundle: Optional[str]) -> Any:
        return SimpleNamespace(bundle_id=bundle, principal_id="ada", tenant_id="acme", project_id="research")

    seat = _Seat()
    found = MotetLockboxHelper(motet("crm-tools"), seat).use(" github ")
    assert isinstance(found, LockboxEntry) and (found.value, found.account, found.hosts) == (
        TOKEN, "octocat", ("api.github.com",))
    assert seat.asked == [("github", "ada")]
    # Runtime code reads an entry through the Lockbox as its own consumer, never through this helper.
    with pytest.raises(PermissionError, match="is for a tools bundle's code"):
        MotetLockboxHelper(motet(None), seat).use("github")
    # Off a bundle seat the vault client has no such call: nothing is read.
    with pytest.raises(PermissionError, match="on its bundle seat only"):
        MotetLockboxHelper(motet("crm-tools"), object()).use("github")
    with pytest.raises(ValueError):
        MotetLockboxHelper(motet("crm-tools"), seat).use("")
    assert seat.asked == [("github", "ada")]
