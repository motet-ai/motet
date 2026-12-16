"""
Motet - SDK Lockbox Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    What the SDK gives a tools bundle's author for a person's Lockbox
    entry. ``permissions.entries`` names entries exactly and a glob names
    none; an item is an id or ``{entry, scopes_needed}``, the scopes held to
    the rule a skills bundle's credential is held to; ``lockbox.use`` is refused for an entry the manifest does not
    name, whatever ``credentials`` names; a bundle that names an entry
    passes lint only as a tools bundle that declares its hosts.
    ``motet.lockbox.use`` returns the entry or raises its state, the
    value never shows in a repr or a message, ``MemoryLockbox`` stands in
    for it in a unit test, and ``LocalRuntime`` answers it from the
    author's own vault file under the seat's rules, and replaces a value
    it served in whatever the call hands back (``ServedValues``).

Dependencies:
    - motet_sdk.lockbox, motet_sdk.permissions, motet_sdk.bundle_types
    - motet_sdk.testing: MockMotetContext, MemoryLockbox
    - motet_sdk.local_runtime: LocalRuntime (in-process)

Usage:
    pytest tests/unit/sdk/test_sdk_lockbox.py -q
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from motet_sdk import LockboxEntry, LockboxEntryUnavailable, LockboxHelper
from motet_sdk import permissions as policy
from motet_sdk.bundle_types import manifest_problems
from motet_sdk.local_runtime import LocalRuntime
from motet_sdk.lockbox import ENTRY_STATES, entries_problems, entry_from_answer
from motet_sdk.testing import MemoryLockbox, MockMotetContext

pytestmark = pytest.mark.unit

TOKEN = "ghp_secretsecretsecret4f2a"


def test_entries_are_named_exactly_and_a_glob_names_none() -> None:
    declared, problems = policy.parse_permissions({"permissions": {"entries": ["github", "google-workspace", "github"]}})
    assert declared.entries == ("github", "google-workspace") and problems == []
    assert declared.to_dict()["entries"] == ["github", "google-workspace"]
    for bad in ("*", "git*", "GitHub", "git hub", "", 7, {"entry": "git*"}, {"entry": None}):
        declared, problems = policy.parse_permissions({"permissions": {"entries": [bad]}})
        assert declared.entries == (), bad
        assert len(problems) == 1 and "is not a Lockbox entry id" in problems[0], bad
    declared, problems = policy.parse_permissions({"permissions": {"entries": "github"}})
    assert declared.entries == () and problems == [
        "permissions.entries is a list of Lockbox entry ids, or of {entry, scopes_needed} for an entry whose sign-in "
        "has to hold scopes"]
    # A manifest that names none declares none.
    assert policy.parse_permissions({"permissions": {"credentials": ["*"]}})[0].entries == ()


GMAIL = "https://www.googleapis.com/auth/gmail.send"


def test_an_entry_may_name_the_scopes_its_sign_in_has_to_hold() -> None:
    declared, problems = policy.parse_permissions({"permissions": {"entries": [
        "github", {"entry": "google_workspace", "scopes_needed": [GMAIL, "openid"]}, {"entry": "linear"}]}})
    assert problems == []
    # The ids stay one list: a plain id and a mapping are the same entry to every rule that reads ids.
    assert declared.entries == ("github", "google_workspace", "linear")
    assert declared.scopes_needed("google_workspace") == (GMAIL, "openid")
    assert declared.scopes_needed("github") == () and declared.scopes_needed("linear") == ()
    assert declared.to_dict()["entries"] == ["github", "google_workspace", "linear"]
    assert declared.to_dict()["entry_scopes"] == {"google_workspace": [GMAIL, "openid"]}
    assert policy.upcall_refusal("crm-tools", "lockbox.use", {"call": "c", "entry": "google_workspace"},
                                 permissions=declared) is None
    # A manifest with plain ids reads as it always has, and its catalog carries no scopes.
    plain, _ = policy.parse_permissions({"permissions": {"entries": ["github"]}})
    assert plain.to_dict()["entry_scopes"] == {} and plain.entry_scopes == ()


@pytest.mark.parametrize("item, says", [
    ({"entry": "google_workspace", "scopes": [GMAIL]}, "names scopes: an entry takes entry, scopes_needed only"),
    ({"entry": "google_workspace", "scopes_needed": GMAIL}, "scopes_needed is a list of at most 32 scopes, each once"),
    ({"entry": "google_workspace", "scopes_needed": [GMAIL, GMAIL]}, "each once"),
    ({"entry": "google_workspace", "scopes_needed": [f"s{i}" for i in range(33)]}, "at most 32 scopes"),
    ({"entry": "google_workspace", "scopes_needed": ["has space"]}, "'has space' is not a scope"),
    ({"entry": "google_workspace", "scopes_needed": [7]}, "7 is not a scope"),
])
def test_an_entrys_scopes_are_held_to_the_skills_credentials_rule(item: Dict[str, Any], says: str) -> None:
    declared, problems = policy.parse_permissions({"permissions": {"entries": [item]}})
    assert declared.entries == () and len(problems) == 1 and says in problems[0], problems


def test_an_entry_named_twice_with_scopes_is_a_problem() -> None:
    twice = [{"entry": "google_workspace", "scopes_needed": [GMAIL]}, "google_workspace"]
    declared, problems = policy.parse_permissions({"permissions": {"entries": twice}})
    assert problems == ["permissions.entries names google_workspace twice: name it once, with the scopes its "
                        "sign-in has to hold"]
    assert declared.scopes_needed("google_workspace") == (GMAIL,)


def test_lockbox_use_needs_the_entry_named_whatever_credentials_names() -> None:
    declared, _ = policy.parse_permissions({"permissions": {"entries": ["github"], "credentials": ["*"]}})
    assert policy.upcall_refusal("crm-tools", "lockbox.use", {"call": "c", "entry": "github"}, permissions=declared) is None
    refused = policy.upcall_refusal("crm-tools", "lockbox.use", {"call": "c", "entry": "google"}, permissions=declared)
    assert refused == ("entries", "bundle 'crm-tools' does not declare the Lockbox entry 'google' under "
                                  "permissions.entries in its manifest")
    star, _ = policy.parse_permissions({"permissions": {"credentials": ["*", "github"]}})
    assert policy.upcall_refusal("crm-tools", "lockbox.use", {"call": "c", "entry": "github"},
                                 permissions=star) is not None
    assert policy.refusal("crm-tools", "entries", permissions=declared) == "bundle 'crm-tools' reached entries without a name"
    # Runtime code is not judged by a manifest.
    assert policy.refusal("core", "entries", name="github", permissions=policy.EMPTY) is None


TOOLS = {"format_version": "1", "type": "tools", "namespace": "crm", "name": "crm-tools", "version": "1",
         "permissions": {"entries": ["github"]}}
CODE = {"tools/repos.py": b"x = 1\n"}


@pytest.mark.parametrize("exec_yaml, problem", [
    (None, "it declares none"),
    (b"runtime: python3.14\n", "it declares none"),
    (b"network: open\n", "open is refused for it"),
    (b"network:\n  hosts: [api.github.com]\n", ""),
    (b"network: none\n", ""),
])
def test_a_bundle_that_names_an_entry_declares_the_hosts_its_code_reaches(exec_yaml: Any, problem: str) -> None:
    files: Dict[str, Any] = {**CODE, **({"config/exec.yaml": exec_yaml} if exec_yaml is not None else {})}
    found = entries_problems(TOOLS, files)
    assert (found == []) if not problem else (len(found) == 1 and problem in found[0] and "github" in found[0])
    assert found == [p for p in manifest_problems(TOOLS, files) if "permissions.entries" in p]


def test_only_a_tools_bundle_names_an_entry_and_a_bundle_that_names_none_is_not_judged() -> None:
    app = {**TOOLS, "type": "app", "name": "crm"}
    found = entries_problems(app, {"agents.yaml": b"agents: []\n"})
    assert len(found) == 1 and "only a tools bundle's code uses a person's Lockbox entry" in found[0]
    assert entries_problems({**TOOLS, "permissions": {}}, CODE) == []
    # A network it cannot read is the exec file's own lint error, not a second one here.
    assert entries_problems(TOOLS, {**CODE, "config/exec.yaml": b"network:\n  hosts: []\n"}) == []


def test_an_answer_is_the_entry_or_its_state_and_the_value_shows_nowhere() -> None:
    entry = entry_from_answer("github", {"state": "connected", "value": TOKEN, "kind": "token",
                                         "account": "octocat", "expires_at": "2999-01-01T00:00:00",
                                         "hosts": ["api.github.com"]})
    assert entry == LockboxEntry(entry="github", value=TOKEN, kind="token", account="octocat",
                                 expires_at="2999-01-01T00:00:00", hosts=("api.github.com",))
    assert TOKEN not in repr(entry) and TOKEN not in str(entry)
    for state in ENTRY_STATES[1:]:
        with pytest.raises(LockboxEntryUnavailable) as raised:
            entry_from_answer("github", {"state": state, "value": None, "reason": "check_failed" if "reconnect" in state else ""})
        assert (raised.value.entry, raised.value.state) == ("github", state)
        assert "'github'" in str(raised.value)
    # Connected with no value is not an entry, and an answer that is no mapping is no entry.
    for answer in ({"state": "connected", "value": None}, {"state": "connected", "value": ""}, None, "connected"):
        with pytest.raises(LockboxEntryUnavailable):
            entry_from_answer("github", answer)
    # needs_scopes names the scopes the sign-in lacks.
    with pytest.raises(LockboxEntryUnavailable) as scoped:
        entry_from_answer("google_workspace", {"state": "needs_scopes", "value": None, "reason": "scopes_missing",
                                               "missing_scopes": [GMAIL]})
    assert (scoped.value.state, scoped.value.missing_scopes) == ("needs_scopes", (GMAIL,))
    assert str(scoped.value) == ("the Lockbox entry 'google_workspace' cannot be used: the person's google_workspace "
                                 "sign-in does not hold every scope this bundle names for it: "
                                 f"{GMAIL} (scopes_missing)")
    # A value the runtime sent with a state that is not connected is never handed on, nor quoted.
    with pytest.raises(LockboxEntryUnavailable) as leaked:
        entry_from_answer("github", {"state": "needs_consent", "value": TOKEN})
    assert TOKEN not in str(leaked.value)


def test_the_mock_context_has_a_lockbox_that_holds_what_the_test_gives_it() -> None:
    assert isinstance(MockMotetContext().lockbox, LockboxHelper)
    with pytest.raises(LockboxEntryUnavailable) as none:
        MockMotetContext().lockbox.use("github")
    assert none.value.state == "needs_connection"

    box = MemoryLockbox({"github": TOKEN, "jira": {"value": "jira-token", "account": "ada"},
                         "slack": "needs_consent", "linear": LockboxEntry(entry="linear", value="lin", kind="sign_in")})
    motet = MockMotetContext(lockbox=box)
    assert motet.lockbox.use("github").value == TOKEN
    assert (motet.lockbox.use("jira").account, motet.lockbox.use("linear").kind) == ("ada", "sign_in")
    with pytest.raises(LockboxEntryUnavailable) as asked:
        motet.lockbox.use("slack")
    assert asked.value.state == "needs_consent"
    assert box.used == ["github", "jira", "linear", "slack"]
    # A mapping with a state raises it with its reason and the scopes a sign-in lacks.
    scoped = MemoryLockbox({"google_workspace": {"state": "needs_scopes", "reason": "scopes_missing",
                                                 "missing_scopes": [GMAIL]}, "drive": "needs_scopes"})
    with pytest.raises(LockboxEntryUnavailable) as lacking:
        MockMotetContext(lockbox=scoped).lockbox.use("google_workspace")
    assert (lacking.value.state, lacking.value.reason, lacking.value.missing_scopes) == (
        "needs_scopes", "scopes_missing", (GMAIL,))
    with pytest.raises(LockboxEntryUnavailable) as bare:
        scoped.use("drive")
    assert (bare.value.state, bare.value.missing_scopes) == ("needs_scopes", ())


def _bundle(root: Path, *, entries: str = "[github]", exec_yaml: str = "network:\n  hosts: [api.github.com]\n") -> Path:
    (root / "commands").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "manifest.yaml").write_text(
        'format_version: "1"\ntype: tools\nnamespace: crm\nname: crm-tools\nversion: "1.0.0"\n'
        f"permissions:\n  entries: {entries}\n", encoding="utf-8")
    if exec_yaml:
        (root / "config" / "exec.yaml").write_text(exec_yaml, encoding="utf-8")
    (root / "commands" / "whoami.py").write_text(
        "from typing import Any, Dict\n\nfrom pydantic import BaseModel\n\nfrom motet_sdk import LockboxEntryUnavailable, MotetContext, motet\n\n\n"
        "class Data(BaseModel):\n    entry: str = 'github'\n\n\n"
        "@motet.command()\ndef whoami(data: Data, motet: MotetContext) -> Dict[str, Any]:\n"
        "    try:\n        found = motet.lockbox.use(data.entry)\n"
        "    except LockboxEntryUnavailable as exc:\n"
        "        return {'state': exc.state, **({'missing': list(exc.missing_scopes)} if exc.missing_scopes else {})}\n"
        "    except PermissionError as exc:\n        return {'refused': str(exc)}\n"
        "    return {'state': 'connected', 'account': found.account, 'last4': found.value[-4:], 'hosts': list(found.hosts)}\n",
        encoding="utf-8")
    return root


def test_the_local_runtime_answers_from_the_authors_own_entries_under_the_seats_rules(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path / "crm-tools")
    held = {"github": {"value": TOKEN, "account": "octocat"}, "jira": "needs_reconnect"}
    with LocalRuntime(bundle, launcher="in-process", fresh=True, lockbox=held) as rt:
        run = rt.call("whoami", {})
        assert run.ok, run.error
        assert run.data == {"state": "connected", "account": "octocat", "last4": "4f2a", "hosts": ["api.github.com"]}
        # An entry the manifest does not name is the seat's refusal, whatever the lockbox holds.
        other = rt.call("whoami", {"entry": "jira"})
        assert "does not declare the Lockbox entry 'jira'" in other.data["refused"]
    assert rt.violations == []

    # The vault file's lockbox section is the same opt-in; a state there is answered as that state.
    (bundle / ".motet").mkdir()
    (bundle / ".motet" / "vault.json").write_text(json.dumps({"lockbox": {"github": "needs_consent"}}))
    with LocalRuntime(bundle, launcher="in-process") as rt:
        assert rt.call("whoami", {}).data == {"state": "needs_consent"}
    with LocalRuntime(bundle, launcher="in-process", fresh=True, lockbox={}) as rt:
        assert rt.call("whoami", {}).data == {"state": "needs_connection"}


def test_the_local_runtime_answers_needs_scopes_as_a_seat_does(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path / "mail-tools", entries=f'[{{entry: github, scopes_needed: ["repo", "{GMAIL}"]}}]')
    # A state answers with the scopes the manifest names.
    with LocalRuntime(bundle, launcher="in-process", fresh=True, lockbox={"github": "needs_scopes"}) as rt:
        assert rt.call("whoami", {}).data == {"state": "needs_scopes", "missing": ["repo", GMAIL]}
    # The author's own sign-in, with what it holds: held to the manifest's list.
    lacking = {"github": {"value": TOKEN, "account": "octocat", "scopes": ["repo"]}}
    with LocalRuntime(bundle, launcher="in-process", fresh=True, lockbox=lacking) as rt:
        assert rt.call("whoami", {}).data == {"state": "needs_scopes", "missing": [GMAIL]}
    holding = {"github": {"value": TOKEN, "account": "octocat", "scopes": ["repo", GMAIL, "openid"]}}
    with LocalRuntime(bundle, launcher="in-process", fresh=True, lockbox=holding) as rt:
        assert rt.call("whoami", {}).data["state"] == "connected"
    # One that says nothing of its scopes is the author's own token, and is not checked.
    with LocalRuntime(bundle, launcher="in-process", fresh=True,
                      lockbox={"github": {"value": TOKEN, "account": "octocat"}}) as rt:
        assert rt.call("whoami", {}).data["state"] == "connected"
    assert rt.violations == []


def test_the_local_runtime_keeps_a_served_value_out_of_what_the_call_hands_back() -> None:
    demo = Path(__file__).resolve().parents[3] / "tests" / "bundles" / "lockbox-demo"
    with LocalRuntime(demo, launcher="in-process", fresh=True, egress=False,
                      lockbox={"github": {"value": TOKEN, "account": "octocat"}}) as rt:
        run = rt.call("github_echo", {})
    assert run.ok, run.error
    assert run.data == {"echoed": "token=***", "account": "octocat"} and TOKEN not in json.dumps(rt.report(), default=str)


def test_served_values_are_replaced_in_text_bytes_and_structures() -> None:
    from motet_sdk.process.served import MAX_VALUES, ServedValues

    served = ServedValues()
    plain = {"a": "text", "b": [1, ("x", b"y")]}
    assert served.scrub(plain) is plain and not served.active  # nothing served: nothing walked
    served.remember(TOKEN)
    served.remember(TOKEN + "-longer")   # a value that contains another is replaced whole
    served.remember("short")             # too short to replace safely: not remembered
    assert served.scrub({"note": f"used {TOKEN}-longer then {TOKEN}", TOKEN: 1, "raw": b"x" + TOKEN.encode(),
                         "rows": [TOKEN, ("a", TOKEN)], "n": 3, "keep": plain}) == {
        "note": "used *** then ***", "***": 1, "raw": b"x***", "rows": ["***", ("a", "***")], "n": 3, "keep": plain}
    assert served.scrub(plain) is plain and served.scrub_text("short stays") == "short stays"
    # The newest values are kept: an old one falls out past the limit.
    few = ServedValues(max_values=2)
    for value in ("first-value-1", "second-value-2", "third-value-3"):
        few.remember(value)
    assert few.scrub("first-value-1 second-value-2 third-value-3") == "first-value-1 *** ***"
    assert MAX_VALUES >= 256


def test_the_local_runtime_gives_no_entry_to_code_that_declares_no_hosts(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path / "crm-tools", exec_yaml="")
    with LocalRuntime(bundle, launcher="in-process", fresh=True, lockbox={"github": TOKEN}) as rt:
        run = rt.call("whoami", {})
    assert run.ok, run.error
    assert "does not declare the hosts its code reaches" in run.data["refused"] and TOKEN not in json.dumps(run.data)
