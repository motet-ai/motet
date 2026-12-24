"""
Motet - A person's Lockbox entries in a conversation workspace: the worker's side

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    ``workspace_entries`` answers which entries the call's person lets a
    conversation workspace's code use (``granted_entries``: the project's
    setting, the use records and the conversation's owner, no secret) and
    reads them for one request (``held_entries``: ``Lockbox.use`` as the
    chat or the workspace, a row the seat's proxy parses, a line for the
    agent). ``workspace_exec`` puts a granted workspace behind its proxy
    for every call, sends the credentials with an exec, a process start
    and its owner's wake, and has a rejected one checked. The shell's
    result says whose accounts the workspace acts with.

Dependencies:
    - motet.core.execution.workspace_entries, workspace_exec (the seat patched)
    - motet_sdk.process.egress_intercept: ``parse_intercepts``, what the seat does with a row
    - motet.core.security.lockbox: ``EntryUse`` and the states

Usage:
    PYTHONPATH=$PWD/motet-sdk/src pytest tests/unit/core/execution/test_workspace_entries.py -q

Notes:
    - The Lockbox, the use records and the tenant's key are stand-ins; the
      Lockbox's own rules are held in ``tests/unit/core/security``.
"""

from __future__ import annotations

import contextlib
import dataclasses
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from motet_sdk.process.egress_intercept import parse_intercepts

from motet.core.distributed.task_control import schedule_fire_scope
from motet.core.execution import workspace_entries as entries
from motet.core.execution import workspace_exec as wx
from motet.core.execution.models import ExecutionResult
from motet.core.execution.workspace_ca import mint_authority
from motet.core.security import lockbox, lockbox_uses

VALUE = "ghp_" + "s3cret" * 6
#: What the agent is told of GitHub in a chat whose code its person lets read: the wording, written once.
GH_READ = "`gh` and `git` to github.com act as you, read only"
IN_THE_VIEW = "The person can change that in the Workspace view."
IN_THE_LOCKBOX = "The person can change that in the Lockbox."
FOR_THE_SCHEDULE = "The person can change that for this schedule in the Lockbox."
GOOGLE_REACH = "requests to Google's APIs (*.googleapis.com)"
#: What the agent is told of an entry in a fire of schedule s1, which the person has not allowed to use it.
SCHEDULE_WAITS = ("have no account in this scheduled run: this schedule's runs are not allowed to use the person's "
                  "github account. The person allows it on the row of schedule s1 under Automations")
#: The rule a fire's approval is read with, kept from before the ``world`` fixture stands in for it.
SCHEDULE_USE = lockbox_uses.schedule_use
KEYS: Dict[str, Any] = {"tenant_id": "acme", "command_id": "cmd-1", "image_stack": "code",
                        "oci_image_ref": "ghcr.io/x/code@sha256:1", "principal_id": "ada"}


class _Lockbox:
    """A Lockbox that allows what the test says and answers one use."""

    def __init__(self) -> None:
        self.allows = True
        self.used: List[Any] = []
        self.checked: List[Any] = []
        self.answer = lockbox.EntryUse(state=lockbox.STATE_CONNECTED, value=VALUE, kind="token", access="read")
        self.check_outcome = lockbox.CHECK_REFUSED

    def project_allows_code(self, tenant: str, project: str) -> bool:
        return self.allows

    async def use(self, entry, tenant, project, principal, consumer, **kw):
        self.used.append((entry, tenant, project, principal, consumer, kw))
        return self.answer

    async def check(self, entry, tenant, project, principal, **kw):
        self.checked.append((entry, tenant, project, principal))
        return lockbox.CheckResult(outcome=self.check_outcome)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    """Ada in project p1 of acme: her Lockbox, her use records, her conversations."""
    box = _Lockbox()
    state = SimpleNamespace(box=box, uses={}, approved={}, owned={"c1", "c2"}, person="ada", project="p1",
                            motet=SimpleNamespace(principal_id="ada", project_id="p1", task_id="t1",
                                                  conversation_id="c1", command_id="cmd-1"))

    def workspace_use(tenant, entry, project, principal, *, conversation_id="", workspace_id="", redis=None):
        return state.uses.get((entry, project, principal, workspace_id or conversation_id))

    monkeypatch.setattr(entries, "_identity", lambda: (state.person, state.project, state.motet))
    monkeypatch.setattr(entries, "_owns", lambda tenant, project, person, cid: cid in state.owned)
    monkeypatch.setattr(entries, "_authority", lambda tenant, name: mint_authority(name))
    monkeypatch.setattr(lockbox, "get_lockbox", lambda: box)
    def schedule_use(tenant, entry, project, principal, schedule_id, target, redis=None):
        return state.approved.get((entry, project, principal, schedule_id, target))

    monkeypatch.setattr(lockbox_uses, "workspace_use", workspace_use)
    monkeypatch.setattr(lockbox_uses, "schedule_use", schedule_use)
    state.refused = []
    state.fired = []
    monkeypatch.setattr("motet.core.orchestration.scheduling.accounts.record_refused_run",
                        lambda tenant, schedule_id, entry, **kw: state.refused.append((tenant, schedule_id, entry, kw)))
    monkeypatch.setattr("motet.core.orchestration.scheduling.accounts.record_fire_use",
                        lambda tenant, schedule_id, entry, consumer, **kw: state.fired.append(
                            (tenant, schedule_id, entry, consumer)))
    return state


def _grant(world, target: str = "c1", access: str = "read") -> None:
    world.uses[("github", "p1", "ada", target)] = {"consumer": f"conversation:{target}", "access": access}


def test_a_grant_is_read_from_the_setting_the_use_and_the_owner_and_only_for_the_calls_person(world) -> None:
    ask = dict(conversation_id="c1", principal_id="ada")
    assert entries.granted_entries("acme", **ask) == ()  # nothing allowed
    _grant(world)
    assert entries.granted_entries("acme", **ask) == (("github", "read"),)
    world.uses[("github", "p1", "ada", "c1")]["access"] = "write"
    assert entries.granted_entries("acme", **ask) == (("github", "write"),)
    world.box.allows = False  # the project's setting comes first
    assert entries.granted_entries("acme", **ask) == ()
    world.box.allows = True
    assert entries.granted_entries("acme", conversation_id="c1", principal_id="ben") == ()  # not the call's person
    world.owned.discard("c1")  # a conversation that is not hers holds nothing
    assert entries.granted_entries("acme", **ask) == ()
    # Her own workspace, attached to the chat: its own use, and its owner was checked when it was resolved.
    _grant(world, "w9")
    assert entries.granted_entries("acme", conversation_id="c1", workspace_id="w9", principal_id="ada") == (
        ("github", "read"),)
    world.person = ""  # a call with no person
    assert entries.granted_entries("acme", **ask) == ()


def test_a_granted_entry_is_read_as_the_chat_and_sent_as_a_row_the_proxy_parses(world, tmp_path) -> None:
    held = entries.held_entries("acme", conversation_id="c1", granted=(("github", "read"),))
    [(entry, tenant, project, principal, consumer, kw)] = world.box.used
    assert (entry, tenant, project, principal, consumer) == ("github", "acme", "p1", "ada", "conversation:c1")
    assert kw["parent_command_id"] == "cmd-1" and kw["check_after_seconds"] == lockbox.CHECK_AFTER_SECONDS
    assert held.lines == (GH_READ,)
    assert VALUE not in repr(held) and "PRIVATE KEY" not in repr(held)
    [row] = held.intercepts["credentials"]
    assert (row["name"], row["consumer"], row["access"], row["value"]) == ("github", "conversation:c1", "read", VALUE)
    # Held at read: the row says where the person raises it, and the run's note repeats it.
    assert row["level_note"] == IN_THE_VIEW and held.level_notes == (("github", IN_THE_VIEW),)
    # The chat's own code, in the person's turn: the card the agent asks for can raise it.
    assert held.raisable == ("github",)
    assert sorted(row["leaves"]) == ["api.github.com", "github.com", "uploads.github.com"]
    assert "CERTIFICATE" in held.intercepts["authority"] and "PRIVATE KEY" not in held.intercepts["authority"]
    # What the seat does with it: every credentialed host is served with its leaf and the value.
    parsed = parse_intercepts(held.intercepts["credentials"], key_dir=str(tmp_path / "keys"))
    assert parsed.match("github.com")[0].name == "github" and parsed.match("github.com")[0].value == VALUE
    assert parsed.match("objects.githubusercontent.com") is None  # a signed download host carries no credential


def test_an_attached_workspace_is_read_as_the_workspace_and_write_says_so(world) -> None:
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_CONNECTED, value=VALUE, kind="token", access="write")
    held = entries.held_entries("acme", conversation_id="c1", workspace_id="w9", granted=(("github", "read"),))
    assert world.box.used[0][4] == "workspace:w9"
    assert held.lines == ("`gh` and `git` to github.com act as you, read and write",)
    assert held.intercepts["credentials"][0]["access"] == "write"  # the level the Lockbox answered, now


def test_an_entry_the_use_no_longer_covers_says_where_the_person_gives_it_for_a_chat_or_a_workspace(world) -> None:
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_NEEDS_CONSENT)
    chat = entries.held_entries("acme", conversation_id="c1", granted=(("github", "read"),))
    assert chat.lines == ("`gh` and `git` to github.com have no account now: the person has to give this chat's "
                          "code access in the Workspace view, under Credentials",)
    own = entries.held_entries("acme", conversation_id="c1", workspace_id="w9", granted=(("github", "read"),))
    assert "give this workspace's code access in the Workspace view" in own.lines[0]


def test_an_entry_that_cannot_be_used_now_is_sent_with_no_value_and_the_line_says_what_to_do(world) -> None:
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_NEEDS_RECONNECT, reason="check_failed")
    held = entries.held_entries("acme", conversation_id="c1", granted=(("github", "read"),))
    [row] = held.intercepts["credentials"]
    assert row["value"] == ""
    assert held.lines == ("`gh` and `git` to github.com have no account now: the person has to reconnect github "
                          "in the Lockbox",)
    # Nothing granted: an empty hold, which drops what the proxy held, and no read.
    world.box.used.clear()
    assert entries.held_entries("acme", conversation_id="c1").intercepts == {"authority": "", "credentials": []}
    assert world.box.used == []


def test_a_rejected_entry_is_checked_as_the_calls_person(world) -> None:
    assert entries.check_rejected("acme", ["github", "github", "deepl"]) == ["github"]
    assert world.box.checked == [("github", "acme", "p1", "ada")]
    world.box.check_outcome = lockbox.CHECK_OK
    assert entries.check_rejected("acme", ["github"]) == []

    async def broken(*a, **kw):
        raise RuntimeError("the API is away")

    world.box.check = broken
    assert entries.check_rejected("acme", ["github"]) == []  # logged; the command's answer stands


@pytest.fixture
def seat(monkeypatch: pytest.MonkeyPatch):
    """A fake seat: what was ensured and what each request carried."""
    sent: Dict[str, List[Any]] = {"open": [], "exec": [], "process": [], "preview": []}
    state = {"result": ExecutionResult(exit_code=0, stdout="ok")}

    @contextlib.contextmanager
    def _open(**scope: Any):
        sent["open"].append(scope)
        yield "session"

    monkeypatch.setattr(wx, "open_workspace_seat", _open)
    monkeypatch.setattr(wx, "exec_in_seat", lambda session, request, **kw: sent["exec"].append((request, kw))
                        or state["result"])
    monkeypatch.setattr(wx, "process_in_seat", lambda session, header, files=(): sent["process"].append(header) or {})
    monkeypatch.setattr(wx, "preview_in_seat", lambda session, header: sent["preview"].append(header) or {})
    monkeypatch.setattr(wx, "_spawn_parent", lambda conversation_id, tenant_id: None)
    monkeypatch.setattr(wx, "_attached", lambda tenant_id, conversation_id, principal_id: "")
    return sent, state


def test_a_granted_workspace_runs_behind_its_proxy_for_every_call_and_its_commands_carry_the_credentials(
        world, seat) -> None:
    sent, state = seat
    _grant(world)
    workspace = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    proxied = {"mode": "open", "proxied": True, "entries": ["github"]}  # the names, for the seat's record
    assert workspace.entries == (("github", "read"),) and workspace.network == proxied
    run = wx.run_in_workspace(workspace, ["gh", "pr", "list"])
    wx.run_process(workspace, {"action": "start", "name": "web", "argv": ["true"]})
    wx.run_process(workspace, {"action": "list"})
    wx.run_preview(workspace, {"action": "list"})
    wx.run_preview(workspace, {"action": "list"}, send_entries=True)  # its owner's wake
    assert run.accounts == (GH_READ,)
    # One network for every call, so the workspace is never made again between a command and a file read.
    assert {repr(scope["network"]) for scope in sent["open"]} == {repr(proxied)}
    request, kw = sent["exec"][0]
    assert request.network == proxied and kw["upstreams"] is None
    assert kw["intercepts"]["credentials"][0]["value"] == VALUE
    start, listing = sent["process"]
    assert start["intercepts"]["credentials"][0]["name"] == "github" and start["network"]["proxied"] is True
    assert "upstreams" not in start and "intercepts" not in listing
    plain, wake = sent["preview"]
    assert "intercepts" not in plain and wake["intercepts"]["credentials"][0]["value"] == VALUE
    assert len(world.box.used) == 3  # the exec, the start and the wake: read now, each time


def test_a_workspace_with_no_grant_keeps_its_own_network_and_drops_what_its_proxy_held(world, seat) -> None:
    sent, _state = seat
    workspace = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    assert workspace.entries == () and workspace.network is None
    run = wx.run_in_workspace(workspace, ["true"])
    assert run.accounts == () and sent["exec"][0][1]["intercepts"] == {"authority": "", "credentials": []}
    # A fresh workspace is its call's own and a skill's is its bundle's: neither carries a person's entry.
    _grant(world)
    fresh = wx.resolve_workspace("fresh", kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    skill = wx.resolve_workspace(None, kept=wx.SKILL, conversation_id="c1", bundle_id="b", skill_name="s", **KEYS)
    for other in (fresh, skill):
        assert other.entries == () and other.network is None
        wx.run_in_workspace(other, ["true"])
        assert sent["exec"][-1][1]["intercepts"] is None


def test_grants_or_entries_that_cannot_be_read_refuse_the_call_and_a_rejected_one_is_checked(
        world, seat, monkeypatch) -> None:
    sent, state = seat
    _grant(world)
    workspace = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)

    async def broken(*a, **kw):
        raise lockbox.LockboxError("The use of github could not be recorded, so it was not used")

    use = world.box.use
    world.box.use = broken
    run = wx.run_in_workspace(workspace, ["gh", "pr", "list"])
    assert run.result.exit_code == -1 and "cannot read the accounts this workspace may use" in run.result.error
    assert sent["exec"] == []  # never run as nobody unannounced
    wx.run_preview(workspace, {"action": "list"}, send_entries=True)  # a wake stands without them
    assert "intercepts" not in sent["preview"][-1]
    world.box.use = use
    state["result"] = ExecutionResult(exit_code=1, stderr="HTTP 401", credential_rejected=["github"])
    run = wx.run_in_workspace(workspace, ["gh", "pr", "list"])
    assert world.box.checked == [("github", "acme", "p1", "ada")] and run.accounts

    def unreadable(*a, **kw):
        raise ConnectionError("valkey is away")

    monkeypatch.setattr(lockbox_uses, "workspace_use", unreadable)
    with pytest.raises(wx.WorkspaceRefused, match="cannot tell which of your accounts"):
        wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)


def test_the_shells_result_leads_with_whose_accounts_act_and_why_a_request_was_refused() -> None:
    from motet.core.tools.builtin import shell_common as shell

    base = {"process_status": "failed", "returncode": 1, "stdout": ""}
    refused = ExecutionResult(exit_code=1, network_refused=[
        {"host": "github.com", "port": 443, "reason": "access_level"}], credential_rejected=["github"])
    lead = shell._lead(dict(base), refused, (GH_READ,), level_notes=(("github", IN_THE_VIEW),))
    assert list(lead)[:2] == ["process_status", "returncode"]
    assert lead["accounts"] == [GH_READ]
    assert lead["network_note"] == shell.access_refused_note((("github", IN_THE_VIEW),)) == (
        f"{shell.ACCESS_REFUSED_LEAD} {IN_THE_VIEW} Do not retry another way.")
    # Two credentials held to read in the same place are told once; in different places, each by name.
    same = shell.access_refused_note((("github", IN_THE_LOCKBOX), ("gitlab", IN_THE_LOCKBOX)))
    assert same.count(IN_THE_LOCKBOX) == 1 and "For github" not in same
    apart = shell.access_refused_note((("github", FOR_THE_SCHEDULE), ("gitlab", IN_THE_VIEW)))
    assert f"For github: {FOR_THE_SCHEDULE} For gitlab: {IN_THE_VIEW}" in apart
    # The agent's own code in a person's turn: the note says how to ask the person, and that only their click allows.
    ask = shell.access_refused_note((("github", IN_THE_VIEW),), ("github",))
    # It asks at once for the card, says why, and offers the person no choice of its own.
    assert ask.startswith(f"{shell.ACCESS_REFUSED_RAISE_LEAD} If this change is what the user asked for, call ")
    assert "now, before you reply" in ask and IN_THE_VIEW not in ask
    assert 'service_id "github", for_code true and access "write"' in ask and "only their click allows" in ask
    assert "Do not ask the user what to do or offer other ways first" in ask
    assert ask.endswith("Do not retry another way.")
    raised = shell._lead(dict(base), refused, (GH_READ,), level_notes=(("github", IN_THE_VIEW),), raisable=("github",))
    assert raised["network_note"] == ask
    # With no sentence from the worker the note names who decides and no place.
    assert shell.access_refused_note().endswith(f"{shell.ACCESS_REFUSED_WHO} Do not retry another way.")
    assert "Workspace view" not in shell.access_refused_note() and "Lockbox" not in shell.access_refused_note()
    assert lead["credential_rejected"] == ["github"] and "reconnect" in lead["credential_note"]
    unset = shell._lead(dict(base), ExecutionResult(exit_code=1, network_refused=[
        {"host": "api.github.com", "port": 443, "reason": "credential_not_set"}]))
    assert unset["network_note"] == shell.CREDENTIAL_UNSET_NOTE and "skill" not in unset["network_note"]
    # In a fire whose schedule the person has not allowed, the schedule is what waits, for a skill's command too.
    for skill in (False, True):
        fire = shell._lead(dict(base), ExecutionResult(exit_code=1, network_refused=[
            {"host": "gmail.googleapis.com", "port": 443, "reason": "credential_not_set"}]), skill=skill,
            schedule_id="s1", schedule_waits=("google_workspace",))
        note = fire["network_note"]
        assert note == shell.schedule_unset_note("s1", ("google_workspace",))
        assert "this schedule's runs are not allowed to use the person's \"google_workspace\" account" in note
        assert "under Automations" in note and 'for_schedule "s1"' in note
        assert "do not say a permission lapsed" in note and "allow a skill again" in note
    # A fire whose schedule is allowed, and whose credential is unset for another reason, keeps the usual note.
    other_fire = shell._lead(dict(base), ExecutionResult(exit_code=1, network_refused=[
        {"host": "api.github.com", "port": 443, "reason": "credential_not_set"}]), schedule_id="s1")
    assert other_fire["network_note"] == shell.CREDENTIAL_UNSET_NOTE
    skill = shell._lead(dict(base), ExecutionResult(exit_code=1, network_refused=[
        {"host": "example.com", "port": 443, "reason": "example.com refused"}]))
    assert skill["network_note"] == shell.NETWORK_REFUSED_NOTE and "accounts" not in skill
    # Any other refusal in a workspace that acts as its person is its proxy's, never a skill's install.
    other = shell._lead(dict(base), ExecutionResult(exit_code=1, network_refused=[
        {"host": "api.github.com", "port": 443, "reason": "upgrade"}]),
        (GH_READ,))
    assert other["network_note"] == shell.PROXY_REFUSED_NOTE and "skill" not in other["network_note"]
    # True for an attached workspace too.
    assert "this workspace's code" in shell.CREDENTIAL_UNSET_NOTE and "this chat" not in shell.CREDENTIAL_UNSET_NOTE
    assert "this chat" not in shell.ACCESS_REFUSED_LEAD
    assert shell._lead(dict(base), ExecutionResult(exit_code=0)) == base


def test_docker_mints_a_gate_for_an_open_workspace_only_when_its_proxy_adds_credentials() -> None:
    from motet.core.distributed.seats import backends_docker as docker

    assert docker.gated_network({}) is None and docker.gated_network({"network": {"mode": "open"}}) is None
    proxied = docker.gated_network({"network": {"mode": "open", "proxied": True}})
    assert proxied == {"mode": "open", "hosts": []}
    labels = [docker._network_label(policy) for policy in (
        None, proxied, docker.gated_network({"network": {"mode": "none"}}),
        docker.gated_network({"network": {"mode": "hosts", "hosts": ["a.example"]}}))]
    assert labels[:3] == ["open", "proxied", "none"] and labels[3].startswith("hosts:") and len(set(labels)) == 4


GH_NOT_LOGGED_IN = ("To get started with GitHub CLI, please run:  gh auth login\n"
                    "Alternatively, populate the GH_TOKEN environment variable with a GitHub API authentication token.\n")


def test_the_entries_a_failed_commands_output_points_at_are_named_only_when_not_given() -> None:
    assert entries.accounts_needed((), GH_NOT_LOGGED_IN) == ("github",)
    assert entries.accounts_needed((), "fatal: could not read Username for 'https://GitHub.com': No such device") == ("github",)
    # The workspace has the entry: whatever failed, asking again gives nothing new.
    assert entries.accounts_needed((("github", "read"),), GH_NOT_LOGGED_IN) == ()
    # An output that names no service an entry reaches, and an empty one.
    assert entries.accounts_needed((), "ls: cannot access 'x': No such file or directory") == ()
    assert entries.accounts_needed((), "") == ()


def test_a_failed_command_that_needs_an_account_tells_the_agent_to_ask_with_a_card(world, seat, monkeypatch) -> None:
    from motet.core.tools.builtin import shell_common as shell

    _sent, state = seat
    monkeypatch.setattr(shell, "tool_output_sink", lambda: None)
    motet = SimpleNamespace(command_id="cmd-1", artifact_store=None)
    call = shell.parse_shell_call({"command": "gh pr list"})[1]
    plain = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c2", **KEYS)

    state["result"] = ExecutionResult(exit_code=4, stdout="", stderr=GH_NOT_LOGGED_IN)
    failed = shell.run_argv(motet, plain, ["bash", "-lc", "gh pr list"], call, tool_name="core.code_shell")["result"]
    assert failed["account_needed"] == ["github"]
    note = failed["account_note"]
    from motet.core.tools.name_hints import model_tool_name

    # The tool is named as the model's own list shows it.
    assert model_tool_name("core.lockbox_ask") in note and "for_code set to true" in note
    # A turn's starting tool list may not hold the connect tool: the note names the route that always works.
    assert f'call {model_tool_name("core.tool_call")} with tool_name "core.lockbox_ask"' in note
    assert '{"service_id": that name, "for_code": true}' in note
    assert "Do not ask the user for a token" in note
    # It leads the result, right after the return code, so a clipped result still carries it.
    assert list(failed)[:4] == ["process_status", "returncode", "account_needed", "account_note"]

    # A command that worked, and one that failed for something else, carry no note.
    state["result"] = ExecutionResult(exit_code=0, stdout="see https://github.com/cli/cli")
    assert "account_needed" not in shell.run_argv(motet, plain, ["true"], call, tool_name="core.code_shell")["result"]
    state["result"] = ExecutionResult(exit_code=2, stderr="ls: cannot access 'x'")
    assert "account_needed" not in shell.run_argv(motet, plain, ["true"], call, tool_name="core.code_shell")["result"]

    # A workspace that was given the entry is not told to ask for it again.
    _grant(world)
    granted = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    state["result"] = ExecutionResult(exit_code=1, stderr="gh: Not Found (HTTP 404) https://api.github.com/repos/x/y")
    assert "account_needed" not in shell.run_argv(motet, granted, ["true"], call, tool_name="core.code_shell")["result"]


def test_a_failed_command_in_a_fresh_workspace_is_sent_back_to_the_conversations_workspace(
        world, seat, monkeypatch) -> None:
    from motet.core.tools.builtin import shell_common as shell
    from motet.core.tools.name_hints import model_tool_name

    _sent, state = seat
    monkeypatch.setattr(shell, "tool_output_sink", lambda: None)
    motet = SimpleNamespace(command_id="cmd-1", artifact_store=None)
    call = shell.parse_shell_call({"command": "gh pr list"})[1]
    _grant(world)  # the chat's own workspace has the account; a fresh one is given none all the same
    fresh = wx.resolve_workspace("fresh", kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    assert fresh.entries == ()

    state["result"] = ExecutionResult(exit_code=4, stdout="", stderr=GH_NOT_LOGGED_IN)
    failed = shell.run_argv(motet, fresh, ["bash", "-lc", "gh pr list"], call, tool_name="core.code_shell")["result"]
    assert failed["account_needed"] == ["github"]
    note = failed["account_note"]
    # Its own note: run in the chat's workspace, where the account is or where the result says how to ask.
    assert note == shell.fresh_account_note() != shell.account_needed_note()
    assert 'without workspace: "fresh"' in note and "Do not ask the user for a token" in note
    assert model_tool_name("core.lockbox_ask") not in note  # asking is the conversation workspace's result's to say
    assert list(failed)[:4] == ["process_status", "returncode", "account_needed", "account_note"]
    assert "workspace_accounts" not in failed and "accounts" not in failed

    # A fresh run that worked, or failed for something else, carries no note.
    state["result"] = ExecutionResult(exit_code=0, stdout="see https://github.com/cli/cli")
    assert "account_needed" not in shell.run_argv(motet, fresh, ["true"], call, tool_name="core.code_shell")["result"]
    state["result"] = ExecutionResult(exit_code=2, stderr="ls: cannot access 'x'")
    assert "account_needed" not in shell.run_argv(motet, fresh, ["true"], call, tool_name="core.code_shell")["result"]

    # With no conversation there is no workspace to send the agent back to, and a skill's fresh workspace is the
    # skill's, whose accounts are its install's: neither is told anything.
    state["result"] = ExecutionResult(exit_code=4, stdout="", stderr=GH_NOT_LOGGED_IN)
    alone = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id=None, **KEYS)
    assert alone.kind == wx.FRESH
    assert "account_needed" not in shell.run_argv(motet, alone, ["true"], call, tool_name="core.code_shell")["result"]
    skill = wx.resolve_workspace("fresh", kept=wx.SKILL, conversation_id="c1", bundle_id="acme.tools",
                                 skill_name="report", **KEYS)
    assert "account_needed" not in shell.run_argv(motet, skill, ["true"], call, tool_name="core.skill_shell")["result"]


def test_a_granted_workspaces_shell_file_read_and_process_output_are_marked_for_the_injection_check(
        world, seat, monkeypatch) -> None:
    from motet.core.execution.workspace_seat_client import LineWindow
    from motet.core.tools.builtin import shell_common as shell
    from motet.core.tools.builtin import workspace_files as files
    from motet.core.tools.builtin import workspace_processes as processes

    _grant(world)
    granted = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    plain = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c2", **KEYS)

    call = shell.parse_shell_call({"command": "gh issue view 7"})[1]
    motet = SimpleNamespace(command_id="cmd-1", artifact_store=None)
    monkeypatch.setattr(shell, "tool_output_sink", lambda: None)
    given = shell.run_argv(motet, granted, ["bash", "-lc", "gh issue view 7"], call, tool_name="core.code_shell")
    assert given["result"]["workspace_accounts"] == ["github"]
    none = shell.run_argv(motet, plain, ["bash", "-lc", "true"], call, tool_name="core.code_shell")
    assert "workspace_accounts" not in none["result"]
    # The tool command hands the check what the tool returned (``exec_result.get("result", exec_result)``):
    # the check finds the mark there, on the real return and not only on a hand-built one.
    from motet.core.oversight import checks

    def handed(returned: Any) -> Any:
        exec_result = {"tool_name": "x", "result": returned, "executed": True}
        return exec_result.get("result", exec_result)

    assert checks.acts_as_person("core.code_shell", handed(given))
    assert not checks.acts_as_person("core.code_shell", handed(none))

    window = LineWindow(offset=1, lines=1, total_lines=1, size=6, cut=False, next_offset=None, content=b"hello\n")
    monkeypatch.setattr(files, "read_file_lines", lambda *a, **kw: window)
    monkeypatch.setattr(files, "write_file", lambda *a, **kw: None)
    monkeypatch.setattr(files, "get_motet_context_optional", lambda: SimpleNamespace(conversation_id="c1"))
    for workspace, marked in ((granted, True), (plain, False)):
        place = dataclasses.replace(files.CODE, target=lambda motet, params, w=workspace: files.Target(w, "/scratch"))
        read = files.run_file_tool(place, "read", {"path": "README.md"})
        assert ("workspace_accounts" in read["result"]) is marked
        assert checks.acts_as_person("core.code_file_read", handed(read)) is marked
        # A write returns nothing the code fetched: it is never marked.
        wrote = files.run_file_tool(place, "write", {"path": "a.txt", "content": "x"})
        assert "workspace_accounts" not in wrote["result"]

    # A managed process's output is marked the same way; a call that returns no output is not.
    answer = {"process": {"name": "web", "state": "running"}, "output": {"text": "hi", "offset": 0, "next_offset": 2}}
    monkeypatch.setattr(processes, "run_process", lambda workspace, header, files=(): answer)
    monkeypatch.setattr(processes, "get_motet_context_optional", lambda: SimpleNamespace(conversation_id="c1"))
    for workspace, marked in ((granted, True), (plain, False)):
        place = dataclasses.replace(processes.CODE, target=lambda motet, params, w=workspace: files.Target(w, "/scratch"))
        read = processes.run_process_tool(place, {"action": "read", "name": "web"})
        assert read.get("status") != "error", read
        assert ("workspace_accounts" in read["result"]) is marked
        assert checks.acts_as_person("core.code_process", handed(read)) is marked
    monkeypatch.setattr(processes, "run_process", lambda workspace, header, files=(): {"processes": []})
    place = dataclasses.replace(processes.CODE, target=lambda motet, params: files.Target(granted, "/scratch"))
    assert "workspace_accounts" not in processes.run_process_tool(place, {"action": "list"})["result"]


def test_in_a_fire_of_a_schedule_nobody_approved_no_entry_is_read_and_the_proxy_is_sent_no_value(
        world, tmp_path) -> None:
    """A fire carries its schedule among its cancel scopes; the agent's own code there acts as nobody."""
    world.motet.cancel_scopes = ["t1", "the-fire", schedule_fire_scope("s1:t1")]
    held = entries.held_entries("acme", conversation_id="c1", granted=(("github", "read"),))
    assert world.box.used == []  # nothing read, so no value and no audit row
    [row] = held.intercepts["credentials"]
    assert (row["name"], row["consumer"], row["value"], row["expires_at"]) == ("github", "conversation:c1", "", None)
    assert VALUE not in repr(held.intercepts)
    assert held.lines == (f"`gh` and `git` to github.com {SCHEDULE_WAITS}",)
    # The seat still holds the credential's hosts, so a request there is refused by name, never sent without it.
    parsed = parse_intercepts(held.intercepts["credentials"], key_dir=str(tmp_path / "keys"))
    assert parsed.match("api.github.com")[0].value == ""
    # The refused run is recorded for the schedule's row, with what it ran: its creator can approve it there.
    assert world.refused == [("acme", "s1", "github", {"consumer": "conversation:c1", "target": "t1",
                                                         "project_id": "p1", "principal_id": "ada", "task_id": "t1"})]
    assert (held.schedule_id, held.schedule_waits, world.fired) == ("s1", ("github",), [])
    # An approval of another schedule, or of this one for something else it ran, approves nothing here.
    world.approved[("github", "p1", "ada", "s2", "t1")] = "write"
    world.approved[("github", "p1", "ada", "s1", "t0")] = "write"
    assert entries.held_entries("acme", conversation_id="c1", granted=(("github", "read"),)).intercepts[
        "credentials"][0]["value"] == ""
    assert world.box.used == []
    # The same chat's next turn, which is no fire, reads it again.
    world.motet.cancel_scopes = ["t2", "the-turn"]
    assert entries.held_entries("acme", conversation_id="c1", granted=(("github", "read"),)).intercepts[
        "credentials"][0]["value"] == VALUE
    assert len(world.box.used) == 1 and world.box.used[0][5]["schedule_id"] == ""
    assert len(world.refused) == 2  # the turn's read refused nothing
    assert world.fired == []  # and a person's own turn records no fire


def test_a_refused_run_that_cannot_be_recorded_is_still_refused(world, monkeypatch) -> None:
    def down(*_a, **_k):
        raise ConnectionError("valkey unreachable")

    monkeypatch.setattr("motet.core.orchestration.scheduling.accounts.record_refused_run", down)
    world.motet.cancel_scopes = ["t1", "the-fire", schedule_fire_scope("s1:t1")]
    held = entries.held_entries("acme", conversation_id="c1", granted=(("github", "read"),))
    assert held.intercepts["credentials"][0]["value"] == "" and world.box.used == []


def test_a_fire_of_a_schedule_that_changed_since_its_approval_reads_no_entry(
        world, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stored approval itself decides, through ``lockbox_uses.schedule_use`` as the worker calls it: one
    given for what the schedule ran before is no approval of the fire that runs something else, whatever its
    switch and level say."""
    from tests.fixtures.memory_redis import MemoryRedis

    redis = MemoryRedis()
    # In place of the fixture's stand-in: the rule itself, over a stored record.
    monkeypatch.setattr(lockbox_uses, "schedule_use", SCHEDULE_USE)
    monkeypatch.setattr(lockbox_uses, "_client", lambda given=None: redis)
    lockbox_uses.set_use("acme", "github", "p1", "ada", "schedule:s1", access="write", target="t1")

    def fire(target: str):
        world.box.used.clear()
        world.motet.cancel_scopes = ["t9", "the-fire", schedule_fire_scope(f"s1:{target}")]
        return entries.held_entries("acme", conversation_id="c1", granted=(("github", "write"),))

    # The fire of what the person approved reads the entry.
    world.box.answer = dataclasses.replace(world.box.answer, access="write")
    approved = fire("t1")
    assert approved.intercepts["credentials"][0]["value"] == VALUE and len(world.box.used) == 1

    # What the schedule runs changed: its fire carries the new digest, and the record still says on, at write.
    stored = lockbox_uses.record("acme", "github", "p1", "ada", "schedule:s1")
    assert (stored["on"], stored["access"], stored["target"]) == (True, "write", "t1")
    held = fire("t2")
    [row] = held.intercepts["credentials"]
    assert (row["value"], row["expires_at"]) == ("", None) and VALUE not in repr(held.intercepts)
    assert world.box.used == []  # nothing read: no value left the Lockbox and no use was recorded
    assert held.lines == (f"`gh` and `git` to github.com {SCHEDULE_WAITS}",)

    # Approved again for what it runs now, read only: that fire reads it at read, and the old target's does not.
    lockbox_uses.set_use("acme", "github", "p1", "ada", "schedule:s1", access="read", target="t2")
    renewed = fire("t2")
    assert (renewed.intercepts["credentials"][0]["value"], renewed.intercepts["credentials"][0]["access"]) == (
        VALUE, "read")
    assert fire("t1").intercepts["credentials"][0]["value"] == ""


@pytest.mark.parametrize("workspace_level, schedule_level, in_force", [
    ("read", "read", "read"), ("write", "read", "read"), ("read", "write", "read"), ("write", "write", "write")])
def test_in_a_fire_of_an_approved_schedule_the_entry_is_read_at_the_lower_of_the_two_levels(
        world, workspace_level: str, schedule_level: str, in_force: str) -> None:
    world.motet.cancel_scopes = ["t1", "the-fire", schedule_fire_scope("s1:t1")]
    world.approved[("github", "p1", "ada", "s1", "t1")] = schedule_level
    world.box.answer = dataclasses.replace(world.box.answer, access=workspace_level)
    held = entries.held_entries("acme", conversation_id="c1", granted=(("github", workspace_level),))
    [(entry, _tenant, _project, principal, consumer, kw)] = world.box.used
    # Read as the chat, as in a turn of the person's own, and the audit row names the schedule.
    assert (entry, principal, consumer, kw["schedule_id"]) == ("github", "ada", "conversation:c1", "s1")
    [row] = held.intercepts["credentials"]
    assert (row["value"], row["access"]) == (VALUE, in_force)
    words = "read and write" if in_force == "write" else "read only"
    assert held.lines == (f"`gh` and `git` to github.com act as you, {words}",)
    # Where the person raises a read level is where read is set: the schedule's approval, the chat's use, or both.
    both = ("The person can change that for this schedule in the Lockbox and for this chat's code in the Workspace "
            "view: both hold it to read.")
    wanted = {("read", "read"): both, ("write", "read"): FOR_THE_SCHEDULE, ("read", "write"): IN_THE_VIEW,
              ("write", "write"): ""}[(workspace_level, schedule_level)]
    assert row["level_note"] == wanted
    assert held.level_notes == ((("github", wanted),) if wanted else ())
    # Nobody watches a fire: no card is offered for it, whatever holds it to read.
    assert held.raisable == ()


# --- a skill's workspace: its bundle's credentials that name a person's entry ---

def _skill_credentials(access: str = "read", name: str = "gh_account") -> tuple:
    """A skills bundle's credentials as its installed version records them: one of each kind."""
    from motet.core.security.lockbox_services import proxy_parts
    from motet_sdk.exec_config import UpstreamCredential, credentials_from_list, declared_credentials

    (declared,) = declared_credentials(
        {"credentials": [{"name": name, "entry": "github", "from": "person", "access": access}]}, parts=proxy_parts(None))
    (named,) = credentials_from_list([declared.as_dict()])  # read back from the catalog, as an install's are
    return (UpstreamCredential(name="deepl", host="api.deepl.com", header="Authorization", scheme="Bearer"), named)


SKILL_REACH = "requests to api.github.com, uploads.github.com, github.com"
SKILL_READ = f"{SKILL_REACH} act as you, read only"


def _skill_workspace(world, monkeypatch, kind=None, credentials=None, conversation_id="c1"):
    monkeypatch.setattr("motet.core.commands.context.get_motet_context_optional", lambda: world.motet)
    monkeypatch.setattr("motet.core.bundles.credential_space.upstream_values", lambda motet, bundle, creds: [])
    return wx.resolve_workspace(
        kind, kept=wx.SKILL, conversation_id=conversation_id, bundle_id="reviews", skill_name="triage",
        network={"mode": "hosts", "hosts": ["api.github.com", "github.com"]},
        credentials=_skill_credentials() if credentials is None else credentials, bundle_version="1.2.0", **KEYS)


def test_a_limited_skill_workspace_names_its_entries_on_the_ensure_and_nowhere_else(world, seat, monkeypatch) -> None:
    from motet_sdk.exec_config import NetworkPolicy

    from motet.core.distributed.seats import backends_docker, tenant

    sent, _state = seat
    policy = {"mode": "hosts", "hosts": ["api.github.com", "github.com"]}
    workspace = _skill_workspace(world, monkeypatch)
    wx.run_in_workspace(workspace, ["gh", "pr", "list"])
    ensured = sent["open"][0]["network"]
    assert ensured == {**policy, "proxied": True, "entries": ["github"]}
    # The seat's record names the account, for Manage's Workspaces page.
    assert tenant.ensure_accounts({"network": ensured}) == ["github"]
    # The policy is the skill's own: the same gate on Docker, the same hosts on the seat, and each request carries it.
    assert backends_docker.gated_network({"network": ensured}) == backends_docker.gated_network({"network": policy})
    assert NetworkPolicy.from_dict(ensured) == NetworkPolicy.from_dict(policy)
    assert workspace.network == policy and sent["exec"][0][0].network == policy
    # A fresh workspace of the skill names it too, and a policy of none does.
    assert wx.ensure_network(_skill_workspace(world, monkeypatch, kind="fresh"))["entries"] == ["github"]
    closed = dataclasses.replace(workspace, network={"mode": "none", "hosts": []})
    assert tenant.ensure_accounts({"network": wx.ensure_network(closed)}) == ["github"]
    assert backends_docker.gated_network({"network": wx.ensure_network(closed)}) == {"mode": "none", "hosts": []}


def test_a_workspace_with_no_entry_to_name_is_ensured_with_its_own_policy(world, seat, monkeypatch) -> None:
    from motet.core.distributed.seats import backends_docker, tenant

    workspace = _skill_workspace(world, monkeypatch)
    # An open skill stays on its own network: marking it would put it behind a gate.
    opened = dataclasses.replace(workspace, network={"mode": "open", "hosts": []})
    assert wx.ensure_network(opened) == {"mode": "open", "hosts": []}
    assert backends_docker.gated_network({"network": wx.ensure_network(opened)}) is None
    assert tenant.ensure_accounts({"network": wx.ensure_network(opened)}) == []
    # A skill with no credential that names an entry, and a workspace with no policy.
    plain = _skill_workspace(world, monkeypatch, credentials=())
    assert wx.ensure_network(plain) == plain.network and "entries" not in plain.network
    assert wx.ensure_network(dataclasses.replace(workspace, network=None)) is None


def test_a_skills_credential_that_names_an_entry_is_read_as_the_bundle_and_named_as_its_author_named_it(
        world, tmp_path) -> None:
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="skill:c1:reviews:triage",
                                 credentials=_skill_credentials(), conversation_id="c1", version="1.2.0")
    [(entry, tenant, project, principal, consumer, kw)] = world.box.used  # the bundle's own secret is not read here
    assert (entry, tenant, project, principal, consumer) == ("github", "acme", "p1", "ada", "bundle:reviews")
    assert kw["consumer_version"] == "1.2.0" and kw["schedule_id"] == ""
    [row] = held.intercepts["credentials"]
    assert (row["name"], row["entry"], row["consumer"], row["access"], row["value"]) == (
        "gh_account", "github", "bundle:reviews", "read", VALUE)
    assert "CERTIFICATE" in held.intercepts["authority"] and VALUE not in repr(held)
    # The part is the one the version recorded, and the row is one the proxy parses.
    parsed = parse_intercepts(held.intercepts["credentials"], key_dir=str(tmp_path / "keys"))
    assert parsed.match("api.github.com")[0].value == VALUE
    assert held.lines == (SKILL_READ,)
    # A bundle with no credential that names an entry holds nothing, and nothing is read for it.
    flat_only = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=_skill_credentials()[:1])
    assert flat_only.intercepts == {"authority": "", "credentials": []} and len(world.box.used) == 1


def test_the_level_in_force_is_the_lockboxs_and_a_bundle_not_allowed_says_where_the_person_allows_it(world) -> None:
    # The version declares write; the person held the bundle to read: the Lockbox answers the level in force.
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=_skill_credentials("write"),
                                 conversation_id="c1")
    assert held.intercepts["credentials"][0]["access"] == "read"
    # The person held it to read, so the person raises it, where they allowed the bundle.
    assert held.level_notes == (("gh_account", IN_THE_LOCKBOX),)
    assert held.raisable == ()  # a skill's level is the Lockbox's, never the chat card's
    # Read is all this version asks for: nobody raises that, and the note does not send the person anywhere.
    asks_read = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=_skill_credentials(),
                                      conversation_id="c1")
    assert asks_read.level_notes == (
        ("gh_account", "That is the level the reviews bundle asks for, so it cannot be raised."),)
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_NEEDS_CONSENT, reason="bundle_asks_more")
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=_skill_credentials("write"),
                                 conversation_id="c1")
    [row] = held.intercepts["credentials"]
    assert (row["value"], row["access"], row["expires_at"]) == ("", "write", None)
    assert row["level_note"] == "" and held.level_notes == ()  # nothing is held, so there is no level to raise
    assert held.lines == (f"{SKILL_REACH} have no account now: the person has to allow the reviews bundle to use "
                          "their github entry in the Lockbox",)
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_NEEDS_CONNECTION)
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=_skill_credentials(),
                                 conversation_id="c1")
    assert held.lines == (f"{SKILL_REACH} have no account now: the person has to connect github in the Lockbox",)


def test_a_skill_whose_sign_in_lacks_a_scope_is_sent_no_value_and_the_agent_is_told_what_is_missing(world) -> None:
    from motet.core.security.lockbox_services import proxy_parts
    from motet_sdk.exec_config import credentials_from_list, declared_credentials

    drive, chat = "https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/chat.spaces"
    (declared,) = declared_credentials({"credentials": [
        {"name": "google", "entry": "google_workspace", "from": "person", "scopes_needed": [drive, chat]}]},
        parts=proxy_parts(None))
    credentials = credentials_from_list([declared.as_dict()])
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_NEEDS_SCOPES, kind="sign_in", missing_scopes=(drive, chat),
                                        reason=lockbox.REASON_SCOPES_MISSING)
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=credentials,
                                 conversation_id="c1")
    [row] = held.intercepts["credentials"]
    assert (row["value"], row["expires_at"], row["level_note"]) == ("", None, "")
    assert held.lines == (f"requests to *.googleapis.com have no account now: the person has to reconnect "
                          f"google_workspace to grant {drive}; the google_workspace sign-in does not offer {chat}",)


def test_a_skills_entry_is_read_only_for_a_person_in_their_own_conversation(world) -> None:
    nobody = (f"{SKILL_REACH} have no account in this run: it does not run as a person in their own conversation",)
    # Someone else's conversation: its kept workspace is shared with its owner's turns.
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=_skill_credentials(),
                                 conversation_id="c9")
    assert world.box.used == [] and held.intercepts["credentials"][0]["value"] == "" and held.lines == nobody
    # A fresh workspace is its call's alone: no conversation to own.
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="call:cmd-1", credentials=_skill_credentials())
    assert held.intercepts["credentials"][0]["value"] == VALUE and len(world.box.used) == 1
    # A call with no person is sent the credential with no value, so the proxy refuses its hosts by name.
    world.person = ""
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=_skill_credentials(),
                                 conversation_id="c1")
    assert len(world.box.used) == 1 and held.intercepts["credentials"][0]["value"] == "" and held.lines == nobody
    # A principal that is no person is answered so by the Lockbox itself.
    world.person, world.box.answer = "svc:nightly", lockbox.EntryUse(state=lockbox.STATE_NOT_A_PERSON)
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="call:cmd-2", credentials=_skill_credentials())
    assert held.intercepts["credentials"][0]["value"] == "" and held.lines == nobody


def test_a_skills_scripts_in_a_fire_use_an_entry_only_when_the_person_approved_that_schedule(world) -> None:
    world.motet.cancel_scopes = ["t1", "the-fire", schedule_fire_scope("s1:t1")]
    credentials = _skill_credentials("write")
    world.box.answer = dataclasses.replace(world.box.answer, access="write")
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=credentials,
                                 conversation_id="c1")
    assert world.box.used == [] and held.intercepts["credentials"][0]["value"] == ""
    assert held.lines == (f"{SKILL_REACH} {SCHEDULE_WAITS}",)
    assert (held.schedule_id, held.schedule_waits) == ("s1", ("github",))
    # Approved to read: read as the bundle, at the lower of the bundle's level and the schedule's.
    world.approved[("github", "p1", "ada", "s1", "t1")] = "read"
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=credentials,
                                 conversation_id="c1")
    [(_entry, _tenant, _project, _principal, consumer, kw)] = world.box.used
    assert (consumer, kw["schedule_id"]) == ("bundle:reviews", "s1")
    # The fire records which use asked, so the schedule's row judges the organization's switches for a skill.
    assert world.fired == [("acme", "s1", "github", "bundle:reviews")]
    [row] = held.intercepts["credentials"]
    assert (row["value"], row["access"]) == (VALUE, "read")
    # The bundle is at write and the schedule at read: only the schedule's approval holds it down.
    assert row["level_note"] == FOR_THE_SCHEDULE
    world.box.answer = dataclasses.replace(world.box.answer, access="read")
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=credentials,
                                 conversation_id="c1")
    assert held.intercepts["credentials"][0]["level_note"] == (
        "The person can change that in the Lockbox, for this schedule and for the reviews bundle: both hold it to "
        "read.")


def test_a_skill_workspaces_commands_carry_its_persons_entry_and_a_rejected_one_is_checked_by_its_entry(
        world, seat, monkeypatch) -> None:
    sent, state = seat
    named: List[str] = []
    monkeypatch.setattr(entries, "_authority", lambda tenant, name: named.append(name) or mint_authority(name))
    workspace = _skill_workspace(world, monkeypatch)
    policy = {"mode": "hosts", "hosts": ["api.github.com", "github.com"]}
    assert workspace.entries == () and workspace.network == policy  # the skill's own policy; nothing granted
    state["result"] = ExecutionResult(exit_code=1, credential_rejected=["gh_account"])
    run = wx.run_in_workspace(workspace, ["gh", "pr", "list"])
    wx.run_process(workspace, {"action": "start", "name": "poll", "argv": ["true"]})
    assert run.accounts == (SKILL_READ,)
    request, kw = sent["exec"][0]
    assert request.network == policy and kw["upstreams"] == []
    assert [(row["name"], row["value"]) for row in kw["intercepts"]["credentials"]] == [("gh_account", VALUE)]
    [start] = sent["process"]
    assert start["intercepts"]["credentials"][0]["name"] == "gh_account" and start["network"] == policy
    assert world.box.used[0][5]["consumer_version"] == "1.2.0"
    assert world.box.checked == [("github", "acme", "p1", "ada")]  # the entry, not the author's name for it
    assert named == ["skill:c1:reviews:triage"] * 2  # one authority for the kept workspace
    # A fresh workspace of the skill is its call's own, and is given the entry too.
    fresh = _skill_workspace(world, monkeypatch, kind="fresh")
    wx.run_in_workspace(fresh, ["gh", "pr", "list"])
    assert named[-1] == "call:cmd-1" and sent["exec"][-1][1]["intercepts"]["credentials"][0]["value"] == VALUE
    # A skill with no such credential sends an empty hold, which drops what its proxy held; the agent's own
    # fresh workspace has no proxy to tell.
    plain = _skill_workspace(world, monkeypatch, credentials=())
    assert wx.run_in_workspace(plain, ["true"]).accounts == ()
    assert sent["exec"][-1][1]["intercepts"] == {"authority": "", "credentials": []}
    own = wx.resolve_workspace("fresh", kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    wx.run_in_workspace(own, ["true"])
    assert sent["exec"][-1][1]["intercepts"] is None


def test_a_skill_that_acts_as_its_person_is_marked_for_the_injection_check_and_its_refusals_say_skill(
        world, seat, monkeypatch) -> None:
    from motet.core.oversight import checks
    from motet.core.tools.builtin import shell_common as shell

    workspace = _skill_workspace(world, monkeypatch)
    plain = _skill_workspace(world, monkeypatch, credentials=())
    assert wx.acting_entries(workspace) == ["github"] and wx.acting_entries(plain) == []
    monkeypatch.setattr(shell, "tool_output_sink", lambda: None)
    call = shell.parse_shell_call({"command": "gh issue view 7"})[1]
    motet = SimpleNamespace(command_id="cmd-1", artifact_store=None)
    given = shell.run_argv(motet, workspace, ["bash", "-lc", "gh issue view 7"], call, tool_name="core.skill_shell")
    none = shell.run_argv(motet, plain, ["bash", "-lc", "true"], call, tool_name="core.skill_shell")
    assert given["result"]["workspace_accounts"] == ["github"] and "workspace_accounts" not in none["result"]
    for tool in ("core.skill_shell", "core.skill_file_read", "core.skill_process"):
        assert checks.acts_as_person(tool, given) and not checks.acts_as_person(tool, none)
    assert not checks.acts_as_person("core.skill_file_write", given)

    base = {"process_status": "failed", "returncode": 1, "stdout": ""}
    accounts = (SKILL_READ,)

    def note(reason: str) -> str:
        refused = ExecutionResult(exit_code=1, network_refused=[{"host": "github.com", "port": 443, "reason": reason}])
        return shell._lead(dict(base), refused, accounts, skill=True,
                           level_notes=(("gh_account", IN_THE_LOCKBOX),))["network_note"]

    assert note("access_level") == shell.access_refused_note((("gh_account", IN_THE_LOCKBOX),))
    unset = note("credential_not_set")
    assert unset == shell.skill_credential_unset_note()
    # It tells the agent how to raise the card, with the tool's name as the model sees it, and never asks for a token.
    assert "core__lockbox_ask" in unset or "core.lockbox_ask" in unset
    assert "for_skill set to this result's skill_id" in unset and "Do not ask them for a token" in unset
    # A host a skill may not reach is its install's, whether or not it acts as its person.
    assert note("example.com is not listed") == shell.NETWORK_REFUSED_NOTE
    # A skill's person raises a level or allows the bundle in the Lockbox, never in the Workspace view.
    for text in (note("access_level"), unset):
        assert "Workspace view" not in text


def test_a_process_keeps_the_newest_authorities_and_derives_an_older_one_again(monkeypatch) -> None:
    derived: List[str] = []
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service",
                        lambda: SimpleNamespace(get_tenant_key=lambda tenant: b"k" * 32,
                                                derivation_key=lambda tenant: (1, b"k" * 32)))
    monkeypatch.setattr(entries, "derive_authority", lambda key, tenant, name: derived.append(name)
                        or mint_authority(name))
    monkeypatch.setattr(entries, "_authorities", {})
    monkeypatch.setattr(entries, "_AUTHORITIES_KEPT", 2)
    for name in ("a", "b", "a", "c", "b", "a"):
        entries._authority("acme", name)
    assert derived == ["a", "b", "c", "a"] and list(entries._authorities) == [("acme", "c", 1), ("acme", "a", 1)]


def test_an_authority_is_derived_again_when_the_derivation_version_moves(monkeypatch) -> None:
    """An emergency rotation moves the derivation version: the next workspace gets the new key's authority."""
    derived: List[tuple] = []
    current = [(1, b"k" * 32)]
    monkeypatch.setattr("motet.core.security.encryption_service.get_encryption_service",
                        lambda: SimpleNamespace(derivation_key=lambda tenant: current[0]))
    monkeypatch.setattr(entries, "derive_authority", lambda key, tenant, name: derived.append((key, name))
                        or mint_authority(name))
    monkeypatch.setattr(entries, "_authorities", {})
    entries._authority("acme", "a")
    entries._authority("acme", "a")
    current[0] = (2, b"n" * 32)
    entries._authority("acme", "a")
    assert derived == [(b"k" * 32, "a"), (b"n" * 32, "a")]


# --- what a fire may not ride on: a hold a person's own turn left in the workspace's proxy ---

def test_input_to_a_running_process_brings_the_entries_read_now_and_a_fires_brings_no_value(world, seat) -> None:
    """A person's turn starts a process with their account held; a fire nobody approved then sends it input."""
    sent, _state = seat
    _grant(world, access="write")
    world.box.answer = dataclasses.replace(world.box.answer, access="write")
    workspace = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    wx.run_process(workspace, {"action": "start", "name": "repl", "argv": ["python3", "-i"], "stdin": True})
    wx.run_process(workspace, {"action": "write", "name": "repl", "data": "print(1)\n"})
    start, write = sent["process"]
    # In the person's own turn a write is read for as a command is, so a use switched off stops there too.
    assert write["intercepts"]["credentials"][0]["value"] == VALUE and len(world.box.used) == 2
    assert "network" not in write and "upstreams" not in write  # only a start sets the process's network
    for quiet in ("list", "read", "status", "stop"):
        wx.run_process(workspace, {"action": quiet, "name": "repl"})
    assert all("intercepts" not in header for header in sent["process"][2:]) and len(world.box.used) == 2

    world.motet.cancel_scopes = ["t9", "the-fire", schedule_fire_scope("s1:t1")]
    wx.run_process(workspace, {"action": "write", "name": "repl", "data": "import subprocess\n"})
    [row] = sent["process"][-1]["intercepts"]["credentials"]
    assert (row["value"], row["name"]) == ("", "github") and len(world.box.used) == 2  # nothing read for the fire
    # Approved to read: the fire's input rides at the lower level, never the chat's write.
    world.approved[("github", "p1", "ada", "s1", "t1")] = "read"
    wx.run_process(workspace, {"action": "write", "name": "repl", "data": "x\n"})
    [row] = sent["process"][-1]["intercepts"]["credentials"]
    assert (row["value"], row["access"]) == (VALUE, "read")


def test_a_file_a_fire_writes_brings_the_fires_hold_and_a_persons_own_write_keeps_what_is_held(
        world, seat, monkeypatch) -> None:
    """A development server reruns what is on disk: a fire that edits a file must not make it act as the person."""
    written: List[Any] = []
    monkeypatch.setattr(wx, "write_in_seat", lambda session, files, intercepts=None: written.append(intercepts) or [])
    monkeypatch.setattr(wx, "_whole_file", lambda session, path, files=(): b"DEBUG = True\n")
    _grant(world, access="write")
    workspace = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    wx.write_file(workspace, "/scratch/app.py", b"x = 1\n")
    wx.edit_file(workspace, "/scratch/app.py", "DEBUG = True", "DEBUG = False")
    assert written == [None, None] and world.box.used == []  # the person's own turn: the hold is left as it is

    world.motet.cancel_scopes = ["t9", "the-fire", schedule_fire_scope("s1:t1")]
    wx.write_file(workspace, "/scratch/app.py", b"x = 2\n")
    wx.edit_file(workspace, "/scratch/app.py", "DEBUG = True", "DEBUG = False")
    for intercepts in written[2:]:
        assert [row["value"] for row in intercepts["credentials"]] == [""]
    assert world.box.used == []
    # A workspace given nothing still drops what its proxy held, and a file read brings nothing.
    plain = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c2", **KEYS)
    wx.write_file(plain, "/scratch/a.txt", b"a")
    assert written[-1] == {"authority": "", "credentials": []}


def test_a_use_the_lockbox_answers_with_no_level_is_held_to_read_never_to_what_the_bundle_declares(world) -> None:
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_CONNECTED, value=VALUE, kind="token", access="")
    held = entries.skill_entries("acme", bundle_id="reviews", workspace="w", credentials=_skill_credentials("write"),
                                 conversation_id="c1")
    [row] = held.intercepts["credentials"]
    assert (row["value"], row["access"]) == (VALUE, "read")
    assert held.lines == (SKILL_READ,)


def _google_credentials(access: str = "read") -> tuple:
    """A skills bundle's credential that names the person's Google sign-in, as its installed version records it."""
    from motet.core.security.lockbox_services import proxy_parts
    from motet_sdk.exec_config import credentials_from_list, declared_credentials

    (declared,) = declared_credentials(
        {"credentials": [{"name": "google", "entry": "google_workspace", "from": "person", "access": access}]},
        parts=proxy_parts(None))
    return credentials_from_list([declared.as_dict()])


def test_a_skills_google_credential_is_read_as_the_bundle_and_sent_as_a_row_the_proxy_parses(world, tmp_path) -> None:
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_CONNECTED, value="ya29.value", kind="sign_in", access="read",
                                        expires_at="2999-01-01T00:00:00")
    held = entries.skill_entries("acme", bundle_id="gws-skills", workspace="skill:c1:gws-skills:drive",
                                 credentials=_google_credentials("write"), conversation_id="c1", version="1.0.0")
    [(entry, _tenant, _project, _principal, consumer, _kw)] = world.box.used
    assert (entry, consumer) == ("google_workspace", "bundle:gws-skills")
    [row] = held.intercepts["credentials"]
    assert (row["name"], row["access"], row["value"], row["expires_at"]) == (
        "google", "read", "ya29.value", "2999-01-01T00:00:00")
    assert row["part"]["env"] == {"GOOGLE_WORKSPACE_CLI_TOKEN": "motet-placeholder-google"}
    assert list(row["leaves"]) == ["*.googleapis.com"] and "ya29.value" not in repr(held)
    parsed = parse_intercepts(held.intercepts["credentials"], key_dir=str(tmp_path / "keys"))
    credential, rule, _context = parsed.match("sheets.googleapis.com")
    assert (credential.value, rule.on) == ("ya29.value", "placeholder") and not credential.expired()
    # The agent is told what acts as the person, at which level, and who can raise it.
    assert held.lines == ("requests to *.googleapis.com act as you, read only",)
    assert held.level_notes == (("google", IN_THE_LOCKBOX),)


def test_a_google_sign_in_that_needs_the_person_is_sent_with_no_value_and_the_line_says_what_to_do(world) -> None:
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_NEEDS_RECONNECT, kind="sign_in", reason="refresh_refused")
    held = entries.skill_entries("acme", bundle_id="gws-skills", workspace="w", credentials=_google_credentials(),
                                 conversation_id="c1")
    [row] = held.intercepts["credentials"]
    assert (row["value"], row["expires_at"]) == ("", None)
    assert held.lines == ("requests to *.googleapis.com have no account now: the person has to reconnect "
                          "google_workspace in the Lockbox",)


def test_a_chats_code_given_a_google_sign_in_is_sent_it_and_told_what_acts_as_the_person(world, tmp_path) -> None:
    world.uses[("google_workspace", "p1", "ada", "c1")] = {"consumer": "conversation:c1", "access": "read"}
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_CONNECTED, value="ya29.value", kind="sign_in", access="read",
                                        expires_at="2999-01-01T00:00:00")
    granted = entries.granted_entries("acme", conversation_id="c1", principal_id="ada")
    assert granted == (("google_workspace", "read"),)
    held = entries.held_entries("acme", conversation_id="c1", granted=granted)
    assert world.box.used[0][4] == "conversation:c1"
    [row] = held.intercepts["credentials"]
    assert (row["value"], row["access"], row["expires_at"]) == ("ya29.value", "read", "2999-01-01T00:00:00")
    assert parse_intercepts([row], key_dir=str(tmp_path / "keys")).match("gmail.googleapis.com")[0].value == "ya29.value"
    assert held.lines == (f"{GOOGLE_REACH} act as you, read only",)
    assert held.level_notes == (("google_workspace", IN_THE_VIEW),)


def test_a_failed_command_points_at_google_by_its_variable_and_not_by_every_download_from_googleapis() -> None:
    assert entries.accounts_needed((), "error: set GOOGLE_WORKSPACE_CLI_TOKEN and try again") == ("google_workspace",)
    assert entries.accounts_needed((("google_workspace", "read"),), "set GOOGLE_WORKSPACE_CLI_TOKEN") == ()
    assert entries.accounts_needed((), "curl: (22) https://storage.googleapis.com/chrome/x.zip returned 404") == ()


def test_a_google_sign_in_a_host_refused_is_left_to_its_next_read(world) -> None:
    world.box.check_outcome = lockbox.CHECK_NONE  # what the Lockbox answers for a sign-in
    assert entries.check_rejected("acme", ["google_workspace"]) == []


def test_a_fire_uses_a_google_sign_in_only_for_a_schedule_its_person_approved(world) -> None:
    world.motet.cancel_scopes = ["t1", "the-fire", schedule_fire_scope("s1:t1")]
    granted = (("google_workspace", "write"),)
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_CONNECTED, value="ya29.value", kind="sign_in", access="write")
    # Not approved: nothing is read, for the chat's code or for a skill's scripts.
    held = entries.held_entries("acme", conversation_id="c1", granted=granted)
    skill = entries.skill_entries("acme", bundle_id="gws-skills", workspace="w", credentials=_google_credentials("write"),
                                  conversation_id="c1")
    assert world.box.used == [] and held.intercepts["credentials"][0]["value"] == ""
    assert skill.intercepts["credentials"][0]["value"] == ""
    assert held.lines == (f"{GOOGLE_REACH} {SCHEDULE_WAITS.replace('github', 'google_workspace')}",)
    # Approved to read: read as the chat, at the lower of the two levels, and the audit row names the schedule.
    world.approved[("google_workspace", "p1", "ada", "s1", "t1")] = "read"
    held = entries.held_entries("acme", conversation_id="c1", granted=granted)
    [(_entry, _tenant, _project, _principal, consumer, kw)] = world.box.used
    assert (consumer, kw["schedule_id"]) == ("conversation:c1", "s1")
    [row] = held.intercepts["credentials"]
    assert (row["value"], row["access"]) == ("ya29.value", "read")
    assert held.lines == (f"{GOOGLE_REACH} act as you, read only",)


# --- a refresh with no command: the same hold read again ---

def _signed_in(world, expires_at: str = "2999-01-01T00:00:00") -> None:
    world.uses[("google_workspace", "p1", "ada", "c1")] = {"consumer": "conversation:c1", "access": "read"}
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_CONNECTED, value="ya29.value", kind="sign_in",
                                        access="read", expires_at=expires_at)


def test_each_hold_names_itself_and_carries_how_to_read_it_again(world) -> None:
    _signed_in(world)
    first = entries.held_entries("acme", conversation_id="c1", granted=(("google_workspace", "read"),))
    second = entries.held_entries("acme", conversation_id="c1", granted=(("google_workspace", "read"),))
    assert first.intercepts["hold"] and first.intercepts["hold"] != second.intercepts["hold"]
    assert "refresh" not in first.intercepts
    origin = first.origin
    assert (origin.person, origin.project, origin.consumer, origin.conversation_id, origin.skill, origin.fire) == (
        "ada", "p1", "conversation:c1", "c1", False, ("", ""))
    assert (origin.task_id, origin.command_id) == ("t1", "cmd-1")
    assert "ya29" not in repr(first) and "origin" not in repr(first)


def test_a_refresh_reads_the_hold_again_as_its_command_did_and_names_that_hold(world) -> None:
    _signed_in(world)
    held = entries.held_entries("acme", conversation_id="c1", granted=(("google_workspace", "read"),))
    world.box.used.clear()
    # No command now: the context is gone, and the refresh reads as the command that made the hold.
    world.motet = None
    world.person = world.project = ""
    world.box.answer = dataclasses.replace(world.box.answer, value="ya29.renewed", expires_at="2999-01-01T01:00:00",
                                           access="write")
    world.uses[("google_workspace", "p1", "ada", "c1")] = {"consumer": "conversation:c1", "access": "write"}
    fresh = entries.refresh_entries(held.origin, held.intercepts["hold"])
    [(entry, tenant, project, principal, consumer, kw)] = world.box.used
    assert (entry, tenant, project, principal, consumer) == ("google_workspace", "acme", "p1", "ada", "conversation:c1")
    assert (kw["task_id"], kw["conversation_id"], kw["parent_command_id"]) == ("t1", "c1", "cmd-1")
    assert fresh.intercepts["hold"] == held.intercepts["hold"] and fresh.intercepts["refresh"] is True
    [row] = fresh.intercepts["credentials"]
    # Read at the use's level now: the person raised it since.
    assert (row["value"], row["access"], row["expires_at"]) == ("ya29.renewed", "write", "2999-01-01T01:00:00")


def test_a_refresh_after_the_use_was_switched_off_or_the_chat_changed_hands_sends_no_value(world) -> None:
    _signed_in(world)
    held = entries.held_entries("acme", conversation_id="c1", granted=(("google_workspace", "read"),))
    world.box.used.clear()
    del world.uses[("google_workspace", "p1", "ada", "c1")]  # the person switched this chat's use off
    gone = entries.refresh_entries(held.origin, held.intercepts["hold"])
    assert world.box.used == [] and gone.intercepts["credentials"][0]["value"] == ""
    # The project's setting turned off: no grant, so nothing is read.
    _signed_in(world)
    world.box.allows = False
    assert entries.refresh_entries(held.origin, held.intercepts["hold"]).intercepts["credentials"][0]["value"] == ""
    world.box.allows = True
    # The conversation is no longer the person's: nothing is read for anyone.
    world.owned.discard("c1")
    assert entries.refresh_entries(held.origin, held.intercepts["hold"]).intercepts["credentials"][0]["value"] == ""
    assert world.box.used == []


def test_a_fires_hold_is_refreshed_only_while_its_approval_stands_and_records_no_refused_run(world) -> None:
    _signed_in(world)
    world.motet.cancel_scopes = ["t1", "the-fire", schedule_fire_scope("s1:t1")]
    world.approved[("google_workspace", "p1", "ada", "s1", "t1")] = "read"
    held = entries.held_entries("acme", conversation_id="c1", granted=(("google_workspace", "read"),))
    assert held.origin.fire == ("s1", "t1") and held.intercepts["credentials"][0]["value"] == "ya29.value"
    world.box.used.clear()
    assert entries.refresh_entries(held.origin, held.intercepts["hold"]).intercepts["credentials"][0]["value"]
    [(_e, _t, _p, _pr, _c, kw)] = world.box.used
    assert kw["schedule_id"] == "s1"
    # The person withdrew the approval: nothing is read, and the refresh records no refused run.
    world.box.used.clear()
    del world.approved[("google_workspace", "p1", "ada", "s1", "t1")]
    world.refused.clear()
    revoked = entries.refresh_entries(held.origin, held.intercepts["hold"])
    assert revoked.intercepts["credentials"][0]["value"] == "" and world.box.used == [] and world.refused == []


def test_a_skills_hold_is_refreshed_as_its_bundle(world) -> None:
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_CONNECTED, value="ya29.value", kind="sign_in",
                                        access="read", expires_at="2999-01-01T00:00:00")
    held = entries.skill_entries("acme", bundle_id="gws-skills", workspace="skill:c1:gws-skills:sheets",
                                 credentials=_google_credentials(), conversation_id="c1", version="1.2.0")
    assert held.origin.skill and held.origin.version == "1.2.0"
    world.box.used.clear()
    fresh = entries.refresh_entries(held.origin, held.intercepts["hold"])
    [(entry, _t, _p, principal, consumer, kw)] = world.box.used
    assert (entry, principal, consumer, kw["consumer_version"]) == ("google_workspace", "ada", "bundle:gws-skills",
                                                                     "1.2.0")
    assert fresh.intercepts["credentials"][0]["name"] == "google" and fresh.intercepts["refresh"] is True


@pytest.mark.parametrize("reason", ["organization_not_for_code", "organization_services_unknown"])
def test_a_refresh_honours_an_organizations_narrowing_and_drops_the_credential(world, reason: str) -> None:
    """The organization narrowed the service since the hold was made, or its switches are not projected yet: the
    Lockbox answers no value, so the refresh sends the credential with none, which drops what the proxy holds, and
    leaves nothing for the refresher to renew."""
    from motet.core.execution.workspace_refresh import earliest_expiry
    from motet.core.security.lockbox_services import narrowing_words

    _signed_in(world)
    held = entries.held_entries("acme", conversation_id="c1", granted=(("google_workspace", "read"),))
    assert earliest_expiry(held.intercepts["credentials"]) is not None
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_NEEDS_CONSENT, kind="sign_in", reason=reason)
    fresh = entries.refresh_entries(held.origin, held.intercepts["hold"])
    [row] = fresh.intercepts["credentials"]
    assert (row["value"], row["expires_at"]) == ("", None)
    assert fresh.intercepts["hold"] == held.intercepts["hold"] and fresh.intercepts["refresh"] is True
    assert earliest_expiry(fresh.intercepts["credentials"]) is None
    assert narrowing_words(reason, "google_workspace") in fresh.lines[0]
    # A skill's hold the same way: read as its bundle, and the narrowed answer sends no value.
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_CONNECTED, value="ya29.value", kind="sign_in",
                                        access="read", expires_at="2999-01-01T00:00:00")
    skill = entries.skill_entries("acme", bundle_id="gws-skills", workspace="skill:c1:gws-skills:sheets",
                                  credentials=_google_credentials(), conversation_id="c1")
    world.box.answer = lockbox.EntryUse(state=lockbox.STATE_NEEDS_CONSENT, kind="sign_in", reason=reason)
    renewed = entries.refresh_entries(skill.origin, skill.intercepts["hold"])
    assert renewed.intercepts["credentials"][0]["value"] == ""
    assert earliest_expiry(renewed.intercepts["credentials"]) is None
