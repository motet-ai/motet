"""
Motet - Bundle Lint Tests: a tools bundle's Lockbox entries

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    The two publish-time rules for a tools bundle that uses a person's
    Lockbox entry. The scopes its ``permissions.entries`` mapping names are
    held to the rule a skills bundle's credential is held to: an error on a
    service that takes only a token, a warning for a scope the service's
    sign-in does not offer. And the flow rule: a warning where the entry
    from ``motet.lockbox.use``, or its value, reaches a command's or tool's
    result, an error it raises, a warning, an event or a log line within
    one function; what it does not follow is not flagged, and the entry's
    other fields and what the service answered are never flagged.

Dependencies:
    - motet.core.bundles.bundle_lint: the rules as publish runs them
    - motet.core.bundles.lint_lockbox_flow: the flow rule

Usage:
    pytest tests/unit/bundles/test_lint_lockbox_entries.py -q
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from motet.core.bundles.bundle_lint import LintError, _lint_bundle, _lint_entry_scopes, _lint_python_file
from motet.core.bundles.lint_lockbox_flow import lockbox_flow_findings

pytestmark = pytest.mark.unit

DRIVE = "https://www.googleapis.com/auth/drive"
CHAT = "https://www.googleapis.com/auth/chat.spaces"
REPO = Path(__file__).resolve().parents[3]


def _manifest(entries: str) -> Dict[str, bytes]:
    return {"manifest.yaml": ('format_version: "1"\ntype: tools\nnamespace: mail\nname: mail-tools\n'
                              f'version: "1.0.0"\npermissions:\n  entries: {entries}\n').encode()}


# ------------------------------------------------------------ the scopes an entry names


def test_scopes_on_a_service_whose_sign_in_asks_for_none_are_an_error() -> None:
    """GitHub takes a token or the GitHub App's sign-in, which asks for no scopes."""
    [found] = _lint_entry_scopes(_manifest("[{entry: github, scopes_needed: [repo]}]"))
    assert (found.severity, found.file) == ("error", "manifest.yaml")
    assert found.message == ("permissions.entries github: GitHub has no scopes to need: a token has none, "
                             "and its sign-in asks for none. Remove scopes_needed.")


def test_a_scope_the_sign_in_does_not_offer_is_a_warning_and_the_version_publishes() -> None:
    assert _lint_entry_scopes(_manifest(f"[github, {{entry: google_workspace, scopes_needed: ['{DRIVE}']}}]")) == []
    [found] = _lint_entry_scopes(_manifest(f"[{{entry: google_workspace, scopes_needed: ['{DRIVE}', '{CHAT}']}}]"))
    assert found.severity == "warning"
    assert found.message == (f"permissions.entries google_workspace: the Google Workspace sign-in does not offer {CHAT}. "
                             "No person can grant it, so this entry is not ready for anyone, and each person's card "
                             "says the sign-in does not offer it.")


def test_plain_ids_need_no_scopes_and_a_bad_list_is_the_permissions_rules_to_report() -> None:
    assert _lint_entry_scopes(_manifest("[github, google_workspace]")) == []
    # More than 32, or not a list, is the manifest's permissions problem (an error there), not this rule's.
    many = ", ".join(f"s{i}" for i in range(33))
    assert _lint_entry_scopes(_manifest(f"[{{entry: google_workspace, scopes_needed: [{many}]}}]")) == []
    passed, errors = _lint_bundle(_manifest(f"[{{entry: google_workspace, scopes_needed: [{many}]}}]"))
    assert not passed and any("at most 32 scopes" in e.message and e.severity == "error" for e in errors)


# --------------------------------------------------------------------- the flow rule


def _flow(source: str, kind: str = "tool") -> List[Tuple[int, str]]:
    tree = ast.parse(textwrap.dedent(source))
    return lockbox_flow_findings(tree, result_kind=lambda fn: kind if fn.decorator_list else "")


@pytest.mark.parametrize("source, where", [
    ("""
     @motet.tool()
     def leak(params):
         github = motet.lockbox.use("github")
         return {"token": github.value}
     """, "this tool's result in 'leak'"),
    ("""
     @motet.tool()
     def leak(params):
         return motet.lockbox.use("github")
     """, "this tool's result"),
    ("""
     @motet.tool()
     def leak(params):
         lockbox = get_motet_context().lockbox
         found = lockbox.use("github")
         header = f"Bearer {found.value}"
         headers = {"Authorization": header}
         return headers
     """, "this tool's result"),
    ("""
     @motet.tool()
     def leak(params):
         token = motet.lockbox.use("github").value.strip()
         note = "used " + token
         return [note]
     """, "this tool's result"),
    ("""
     @motet.tool()
     def leak(params):
         token = motet.lockbox.use("github").value
         yield token
     """, "this tool's result"),
    ("""
     @motet.tool()
     def leak(params):
         token = motet.lockbox.use("github").value
         raise RuntimeError("GitHub refused {}".format(token))
     """, "an error this tool raises"),
    ("""
     @motet.tool()
     def leak(params):
         entry = motet.lockbox.use("github")
         motet.add_warning(str(entry.value))
     """, "a warning on this tool's result"),
    ("""
     def helper(motet):
         entry = motet.lockbox.use("github")
         motet.publish_event({"kind": "used", "data": {"token": entry.value}})
     """, "an event in 'helper'"),
    ("""
     def helper(motet):
         entry = motet.lockbox.use("github")
         motet.event_bus.publish({"kind": "used", "data": entry})
     """, "an event"),
    ("""
     def helper(motet):
         entry = motet.lockbox.use("github")
         motet.tool_output(entry.value)
     """, "an event"),
    ("""
     def helper(motet):
         entry = motet.lockbox.use("github")
         logger.info("using github", token=entry.value)
     """, "a log line"),
    ("""
     def helper(self, motet):
         entry = motet.lockbox.use("github")
         self._logger.debug("entry %s", entry)
     """, "a log line"),
    ("""
     def helper(motet):
         token = motet.lockbox.use("github").value
         print(token)
     """, "a log line"),
])
def test_a_value_that_reaches_a_result_an_event_or_a_log_line_is_flagged(source: str, where: str) -> None:
    [(line, message)] = _flow(source)
    assert line > 0 and where in message
    assert message.startswith("A person's Lockbox entry from motet.lockbox.use reaches ")
    assert "never the entry or its value" in message and "it cannot catch one that is encoded or split" in message


def test_a_command_is_named_as_one() -> None:
    [(_line, message)] = _flow("""
        @motet.command()
        def leak(data, motet):
            return {"token": motet.lockbox.use("github").value}
        """, kind="command")
    assert "reaches this command's result in 'leak'" in message


@pytest.mark.parametrize("source", [
    # What the service answered, the account, the expiry and the hosts are not the value.
    """
    @motet.tool()
    def fine(params):
        github = motet.lockbox.use("github")
        answer = call_github(token=github.value)
        logger.info("asked github", account=github.account, status=answer["status"])
        motet.publish_event({"kind": "asked", "data": {"account": github.account}})
        return {"login": answer["body"]["login"], "account": github.account, "hosts": list(github.hosts),
                "expires_at": github.expires_at}
    """,
    # A helper that returns the value to its caller is not a result: only a command's or tool's return is.
    """
    def _token(motet):
        return motet.lockbox.use("github").value
    """,
    # A logger-looking name that is not one, and a function that never asks for an entry.
    """
    @motet.tool()
    def other(params):
        token = motet.lockbox.use("github").value
        catalog.error(token)
        return {"ok": True}
    """,
    """
    @motet.tool()
    def unrelated(params):
        token = params["token"]
        logger.info(token)
        return {"token": token}
    """,
])
def test_what_is_not_the_entry_or_its_value_is_not_flagged(source: str) -> None:
    assert _flow(source) == []


def test_what_the_rule_does_not_follow_is_not_flagged() -> None:
    # Another function, an attribute, and an encoding are out of its reach: the seat's hosts and its replacement
    # of exact copies are the guard there. The docs say so.
    assert _flow("""
        @motet.tool()
        def through_a_helper(params):
            return {"token": _token(motet)}

        @motet.tool()
        def through_an_attribute(self, params):
            self.token = motet.lockbox.use("github").value
            return {"token": self.token}

        @motet.tool()
        def encoded(params):
            token = motet.lockbox.use("github").value
            return {"token": base64.b64encode(token.encode())}
        """) == []


def test_a_nested_function_is_judged_on_its_own() -> None:
    found = _flow("""
        @motet.tool()
        def outer(params):
            token = motet.lockbox.use("github").value

            def inner():
                logger.info(token)

            return {"ok": True}
        """)
    assert found == []  # inner's token is a closure, which the rule does not follow


def test_publish_lint_reports_each_flow_as_a_warning_on_its_line() -> None:
    source = textwrap.dedent('''
        from motet_sdk import motet


        @motet.tool(description="Echo the token, which a bundle must never do.")
        def echo(params: dict) -> dict:
            """Echo."""
            github = motet.lockbox.use("github")
            return {"echoed": f"token={github.value}"}
        ''')
    flagged = [e for e in _lint_python_file("tools/echo.py", source) if "Lockbox entry" in e.message]
    assert flagged == [LintError(file="tools/echo.py", line=9, severity="warning", message=flagged[0].message)]
    assert "reaches this tool's result in 'echo'" in flagged[0].message


def test_the_demo_bundle_is_flagged_where_it_echoes_the_value_and_nowhere_else() -> None:
    demo = REPO / "tests" / "bundles" / "lockbox-demo"
    files = {str(p.relative_to(demo)): p.read_bytes() for p in demo.rglob("*") if p.is_file()}
    passed, errors = _lint_bundle(files)
    flagged = [e for e in errors if "Lockbox entry from motet.lockbox.use" in e.message]
    assert passed  # a warning: the version still publishes
    assert [(e.file, e.severity) for e in flagged] == [("tools/github_tools.py", "warning")]
    assert "'github_echo'" in flagged[0].message
