"""
Motet - The one exec route: resolving a workspace and running in it

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``resolve_workspace``: the kept kind by default with a conversation, a
    fresh one keyed on the command id without, the refusal of a kept kind
    with no conversation, of an unknown kind, and of a call with no tenant
    or (for fresh) no command id. A spawn child's kept workspaces are its
    parent conversation's (from the stored parentage and its kind), a
    workflow child keeps its own, an unreadable parentage is refused, and a
    child cannot reset the workspace it shares. ``run_in_workspace``: the argv, cwd and
    files reach the seat in one session; the outputs are read in that same
    session (before a fresh workspace's discard) and only after a
    successful run. A skill workspace's network policy goes with its execs
    and its process starts; the conversation workspace sends none. Its
    credentialed upstreams are read for each exec and process start (as
    the bundle, with an audit row each) and go on that request's header
    only: not the request model, not the ensure. Its delivered secrets
    (``delivery: env | file``) are read for each exec only, never for a
    process start or a write to a running process, and the files read back
    for that exec are scrubbed of them.

Dependencies:
    - motet.core.execution.workspace_exec (open_workspace_seat, exec_in_seat and read_in_seat patched)
    - motet.core.conversations.lineage (the parentage read patched)

Usage:
    pytest tests/unit/core/execution/test_workspace_exec.py -q
"""

from __future__ import annotations

import contextlib
from typing import Any, Dict, List

import pytest

from motet.core.execution import workspace_exec as wx
from motet.core.execution.models import ExecutionInputFile, ExecutionResult

KEYS = dict(tenant_id="acme", command_id="cmd-1", image_stack="code", oci_image_ref="ghcr.io/x/code@sha256:1")


def test_the_kept_kind_is_the_default_with_a_conversation_and_fresh_without() -> None:
    kept = wx.resolve_workspace(None, kept=wx.SKILL, conversation_id="c1", bundle_id="b", skill_name="pdf", **KEYS)
    assert (kept.kind, kept.conversation_id, kept.call_id, kept.bundle_id, kept.skill_name) == ("skill", "c1", "", "b", "pdf")
    fresh = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id=None, **KEYS)
    assert (fresh.kind, fresh.call_id, fresh.conversation_id) == ("fresh", "cmd-1", "")
    asked = wx.resolve_workspace("Fresh", kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    assert (asked.kind, asked.call_id, asked.conversation_id) == ("fresh", "cmd-1", "c1")


@pytest.mark.parametrize("choice, kept, overrides, cause", [
    ("conversation", wx.CONVERSATION, {"conversation_id": ""},
     "workspace: conversation needs a conversation; pass workspace: fresh for a clean one"),
    ("skill", wx.SKILL, {"conversation_id": None}, "workspace: skill needs a conversation; pass workspace: fresh"),
    ("skill", wx.CONVERSATION, {"conversation_id": "c1"}, "workspace must be 'conversation' or 'fresh', not 'skill'"),
    (None, wx.CONVERSATION, {"conversation_id": "c1", "tenant_id": None}, "needs the call's tenant"),
    ("fresh", wx.SKILL, {"conversation_id": "c1", "command_id": ""}, "keyed on the call's command id"),
])
def test_a_workspace_the_call_cannot_have_is_refused_with_the_cause(choice, kept, overrides, cause) -> None:
    with pytest.raises(wx.WorkspaceRefused, match=cause.replace("(", r"\(").replace(")", r"\)")):
        wx.resolve_workspace(choice, kept=kept, **{**KEYS, **overrides})


class _Parentage:
    """The tenant's parentage hashes, read through the lineage module's one Redis call."""

    def __init__(self, hashes: Dict[str, Dict[str, str]], fail: bool = False) -> None:
        self.hashes, self.fail, self.reads = hashes, fail, []

    def hgetall(self, key: str) -> Dict[str, str]:
        self.reads.append(key)
        if self.fail:
            raise ConnectionError("valkey down")
        return self.hashes.get(key, {})


@pytest.fixture
def parentage(monkeypatch: pytest.MonkeyPatch):
    from motet.core.conversations import lineage

    store = _Parentage({
        "acme:conv:parentage:iso-spawn": {"parent": "c1", "root": "c1", "kind": lineage.SPAWN_CHILD_KIND},
        "acme:conv:parentage:iso-wf": {"parent": "c1", "root": "c1", "kind": "workflow_isolate"},
    })
    monkeypatch.setattr(lineage, "_lineage_call", lambda op: op(store))
    return store


def test_a_spawn_child_works_in_its_parents_kept_workspaces(parentage) -> None:
    code = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="iso-spawn", **KEYS)
    assert (code.kind, code.conversation_id, code.shared_by) == ("conversation", "c1", "iso-spawn")
    skill = wx.resolve_workspace(None, kept=wx.SKILL, conversation_id="iso-spawn", bundle_id="b", skill_name="pptx",
                                 **KEYS)
    assert (skill.conversation_id, skill.bundle_id, skill.skill_name, skill.shared_by) == ("c1", "b", "pptx", "iso-spawn")
    # A fresh workspace is the call's own; no parentage is read for it.
    reads = len(parentage.reads)
    fresh = wx.resolve_workspace("fresh", kept=wx.CONVERSATION, conversation_id="iso-spawn", **KEYS)
    assert (fresh.conversation_id, fresh.shared_by, len(parentage.reads)) == ("iso-spawn", "", reads)


def test_a_workflow_child_and_a_top_conversation_keep_their_own(parentage) -> None:
    for cid in ("iso-wf", "c1"):
        workspace = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id=cid, **KEYS)
        assert (workspace.conversation_id, workspace.shared_by) == (cid, "")


def test_an_unreadable_parentage_refuses_the_call(parentage) -> None:
    parentage.fail = True
    with pytest.raises(wx.WorkspaceRefused, match="cannot tell whose workspace this conversation works in"):
        wx.resolve_workspace(None, kept=wx.SKILL, conversation_id="iso-spawn", bundle_id="b", skill_name="pptx", **KEYS)


def test_a_spawn_child_cannot_reset_the_workspace_it_shares(parentage, monkeypatch: pytest.MonkeyPatch) -> None:
    discarded: List[Any] = []
    monkeypatch.setattr(wx, "reset_workspace", lambda **names: discarded.append(names))
    shared = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="iso-spawn", **KEYS)
    with pytest.raises(wx.WorkspaceRefused, match="cannot reset it"):
        wx.reset(shared)
    wx.reset(wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS))
    assert [d["conversation_id"] for d in discarded] == ["c1"]


@pytest.fixture
def seat(monkeypatch: pytest.MonkeyPatch):
    """A fake seat session: records what was opened, run and read, in order."""
    log: List[Any] = []
    state: Dict[str, Any] = {"result": ExecutionResult(exit_code=0, stdout="ok"), "read": []}

    @contextlib.contextmanager
    def _open(**scope: Any):
        log.append(("open", scope))
        yield "session"
        log.append(("close", scope["call_id"]))

    monkeypatch.setattr(wx, "open_workspace_seat", _open)
    monkeypatch.setattr(wx, "exec_in_seat", lambda session, request, **kw: log.append(("exec", request)) or state["result"])
    monkeypatch.setattr(wx, "read_in_seat", lambda session, paths: log.append(("read", paths)) or state["read"])
    return log, state


def test_a_run_reaches_the_seat_and_its_outputs_are_read_before_the_session_ends(seat) -> None:
    log, state = seat
    state["read"] = [("/scratch/a.csv", b"1,2", None), ("/scratch/b.csv", None, "/scratch/b.csv is not in the workspace")]
    workspace = wx.resolve_workspace("fresh", kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    run = wx.run_in_workspace(workspace, ["python3", "job.py"], cwd="/scratch/skills/pdf", timeout_seconds=30,
                              input_files=[ExecutionInputFile(path="/scratch/job.py", content=b"print(1)")],
                              output_paths=["/scratch/a.csv", "/scratch/b.csv"], correlation_id="cmd-1")
    assert [entry[0] for entry in log] == ["open", "exec", "read", "close"]
    scope = log[0][1]
    assert (scope["call_id"], scope["image_stack"], scope["oci_image_ref"]) == ("cmd-1", "code", "ghcr.io/x/code@sha256:1")
    request = log[1][1]
    assert (request.argv, request.cwd, request.timeout_seconds, request.correlation_id) == (
        ["python3", "job.py"], "/scratch/skills/pdf", 30, "cmd-1")
    assert [f.path for f in request.input_files] == ["/scratch/job.py"]
    assert run.result.stdout == "ok"
    assert run.outputs == [("/scratch/a.csv", b"1,2", None), ("/scratch/b.csv", None, "/scratch/b.csv is not in the workspace")]


def test_a_skills_network_rides_its_exec_and_its_process_starts_and_nothing_else(seat, monkeypatch) -> None:
    log, _state = seat
    deepl = {"mode": "hosts", "hosts": ["api.deepl.com"]}
    sent: List[Dict[str, Any]] = []
    monkeypatch.setattr(wx, "process_in_seat", lambda session, header, files=(): sent.append(header) or {})
    skill = wx.resolve_workspace(None, kept=wx.SKILL, conversation_id="c1", bundle_id="deepl", skill_name="translate",
                                 network=deepl, **KEYS)
    wx.run_in_workspace(skill, ["true"])
    wx.run_process(skill, {"action": "start", "name": "web", "argv": ["true"]})
    wx.run_process(skill, {"action": "list"})
    own = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    wx.run_in_workspace(own, ["true"])
    requests = [entry[1] for entry in log if entry[0] == "exec"]
    assert [r.network for r in requests] == [deepl, None]
    assert [h.get("network") for h in sent] == [deepl, None]


def test_a_skills_credentials_are_read_for_each_exec_and_process_start_and_ride_only_their_header(
        seat, monkeypatch) -> None:
    from motet_sdk.exec_config import UpstreamCredential

    from motet.core.bundles import credential_space
    from motet.core.commands import context as context_mod

    log, _state = seat
    deepl = UpstreamCredential("deepl", "api.deepl.com", "Authorization", "DeepL-Auth-Key")
    reads: List[Any] = []
    monkeypatch.setattr(context_mod, "get_motet_context_optional", lambda: "motet")
    monkeypatch.setattr(credential_space, "upstream_values", lambda motet, bundle, creds: reads.append((motet, bundle))
                        or [{"name": "deepl", "host": "api.deepl.com", "header": "Authorization", "value": "k"}])
    headers: List[Any] = []
    monkeypatch.setattr(wx, "exec_in_seat", lambda session, request, **kw: headers.append(kw) or ExecutionResult(exit_code=0))
    monkeypatch.setattr(wx, "process_in_seat", lambda session, header, files=(): headers.append(header) or {})
    skill = wx.resolve_workspace(None, kept=wx.SKILL, conversation_id="c1", bundle_id="deepl-skills",
                                 skill_name="translate", network={"mode": "hosts", "hosts": ["api.deepl.com"]},
                                 credentials=(deepl,), **KEYS)
    wx.run_in_workspace(skill, ["true"])
    wx.run_process(skill, {"action": "start", "name": "web", "argv": ["true"]})
    wx.run_process(skill, {"action": "read", "name": "web"})
    assert reads == [("motet", "deepl-skills"), ("motet", "deepl-skills")]
    assert [h.get("upstreams") for h in headers] == [[{"name": "deepl", "host": "api.deepl.com",
                                                       "header": "Authorization", "value": "k"}]] * 2 + [None]
    opened = [entry[1] for entry in log if entry[0] == "open"]
    # The ensure never carries them.
    assert opened and all("upstreams" not in scope and "credentials" not in scope for scope in opened)


def test_a_skills_credentials_are_read_as_the_bundle_and_an_unset_one_has_no_value(monkeypatch) -> None:
    from motet_sdk.bundle_credentials import BundleSecretMissing
    from motet_sdk.exec_config import UpstreamCredential

    from motet.core.bundles.credential_space import upstream_values
    from motet.core.commands.context.state import running_bundle_id

    class _Vault:
        def get_credential(self, name: str):
            assert running_bundle_id(None) == "deepl-skills"  # the bundle's own space, audited as its read
            if name == "geo":
                raise BundleSecretMissing("deepl-skills", "geo")
            return {"value": "s3cret"} if name == "deepl" else None

    motet = type("M", (), {"vault": _Vault()})()
    creds = [UpstreamCredential("deepl", "api.deepl.com", "Authorization", "DeepL-Auth-Key"),
             UpstreamCredential("geo", "api.geo.test", "X-Api-Key"), UpstreamCredential("map", "api.map.test", "X-Key")]
    assert upstream_values(motet, "deepl-skills", creds) == [
        {"name": "deepl", "host": "api.deepl.com", "header": "Authorization", "value": "DeepL-Auth-Key s3cret"},
        {"name": "geo", "host": "api.geo.test", "header": "X-Api-Key", "value": ""},
        {"name": "map", "host": "api.map.test", "header": "X-Key", "value": ""},
    ]
    assert running_bundle_id(None) is None
    with pytest.raises(RuntimeError, match="no vault"):
        upstream_values(type("M", (), {"vault": None})(), "deepl-skills", creds)
    # A credential that names a person's Lockbox entry is not the bundle's secret: it is never read as one.
    from motet.core.security.lockbox_services import proxy_parts
    from motet_sdk.exec_config import declared_credentials

    theirs = declared_credentials({"credentials": [{"name": "github", "entry": "github", "from": "person"}]},
                                  parts=proxy_parts(None))
    assert upstream_values(motet, "deepl-skills", [*theirs, creds[0]]) == [
        {"name": "deepl", "host": "api.deepl.com", "header": "Authorization", "value": "DeepL-Auth-Key s3cret"}]
    assert upstream_values(type("M", (), {"vault": None})(), "deepl-skills", theirs) == []


def test_files_written_under_the_kept_folder_are_read_with_the_outputs(seat) -> None:
    log, state = seat
    state["result"] = ExecutionResult(exit_code=0, written_files=["/scratch/outputs/deck.pptx", "/scratch/build.js"])
    workspace = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    wx.run_in_workspace(workspace, ["node", "build.js"], output_paths=["/scratch/notes.md"], list_written=True,
                        keep_written_under="/scratch/outputs")
    assert log[1][1].list_written is True
    assert log[2] == ("read", ["/scratch/notes.md", "/scratch/outputs/deck.pptx"])
    log.clear()
    state["result"] = ExecutionResult(exit_code=0, written_files=["/scratch/build.js"])
    run = wx.run_in_workspace(workspace, ["true"], list_written=True, keep_written_under="/scratch/outputs")
    assert run.outputs is None and [entry[0] for entry in log] == ["open", "exec", "close"]  # nothing to read


@pytest.mark.parametrize("result", [
    ExecutionResult(exit_code=1), ExecutionResult(exit_code=0, timed_out=True), ExecutionResult(exit_code=-1, error="down"),
])
def test_outputs_are_not_read_when_the_run_did_not_succeed(seat, result) -> None:
    log, state = seat
    state["result"] = result
    workspace = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    run = wx.run_in_workspace(workspace, ["false"], output_paths=["/scratch/a"])
    assert run.outputs is None and [entry[0] for entry in log] == ["open", "exec", "close"]


def test_a_skills_delivered_secrets_go_with_each_exec_and_never_with_a_process(seat, monkeypatch) -> None:
    from motet_sdk.exec_config import DeliveredCredential, UpstreamCredential

    from motet.core.bundles import credential_space
    from motet.core.commands import context as context_mod

    log, state = seat
    secret = "pg-secret-0123456789"
    row = {"name": "db_password", "delivery": "env", "env": "PGPASSWORD", "value": secret}
    reads: List[Any] = []
    monkeypatch.setattr(context_mod, "get_motet_context_optional", lambda: "motet")
    monkeypatch.setattr(credential_space, "upstream_values", lambda motet, bundle, creds: [])
    monkeypatch.setattr(credential_space, "delivered_values",
                        lambda motet, bundle, creds: reads.append((motet, bundle, len(creds))) or [row])
    sent: List[Any] = []
    monkeypatch.setattr(wx, "exec_in_seat", lambda session, request, **kw: sent.append(kw) or ExecutionResult(exit_code=0))
    monkeypatch.setattr(wx, "process_in_seat", lambda session, header, files=(): sent.append(header) or {})
    state["read"] = [("/scratch/out.txt", f"pw={secret}".encode(), None)]
    creds = (DeliveredCredential("db_password", "env", "PGPASSWORD"),
             UpstreamCredential("deepl", "api.deepl.com", "Authorization"))
    skill = wx.resolve_workspace(None, kept=wx.SKILL, conversation_id="c1", bundle_id="pg-skills", skill_name="report",
                                 network={"mode": "hosts", "hosts": ["api.deepl.com"]}, credentials=creds, **KEYS)
    run = wx.run_in_workspace(skill, ["true"], output_paths=["/scratch/out.txt"])
    wx.run_process(skill, {"action": "start", "name": "web", "argv": ["true"]})
    wx.run_process(skill, {"action": "write", "name": "web", "input": "x"})
    assert reads == [("motet", "pg-skills", 2)]  # read for the exec alone
    assert sent[0]["delivered"] == [row]
    assert all("delivered" not in header for header in sent[1:])  # a process outlives the call: it gets none
    assert run.outputs == [("/scratch/out.txt", b"pw=***", None)]  # a file the call returns is its output too
    # A skill with none, and the conversation's own workspace, send none and read nothing.
    plain = wx.resolve_workspace(None, kept=wx.SKILL, conversation_id="c1", bundle_id="deepl", skill_name="t",
                                 credentials=creds[1:], **KEYS)
    own = wx.resolve_workspace(None, kept=wx.CONVERSATION, conversation_id="c1", **KEYS)
    wx.run_in_workspace(plain, ["true"])
    wx.run_in_workspace(own, ["true"])
    assert [kw.get("delivered") for kw in sent[3:]] == [None, None] and len(reads) == 1


def test_a_skills_delivered_secrets_are_read_as_the_bundle_and_an_unset_one_is_left_out(monkeypatch) -> None:
    from motet_sdk.bundle_credentials import BundleSecretMissing
    from motet_sdk.exec_config import DeliveredCredential, UpstreamCredential

    from motet.core.bundles.credential_space import delivered_values
    from motet.core.commands.context.state import running_bundle_id

    class _Vault:
        def get_credential(self, name: str):
            assert running_bundle_id(None) == "pg-skills"  # the bundle's own space, audited as its read
            if name == "gone":
                raise BundleSecretMissing("pg-skills", "gone")
            return {"value": "s3cret-value"} if name == "db_password" else None

    motet = type("M", (), {"vault": _Vault()})()
    creds = [DeliveredCredential("db_password", "env", "PGPASSWORD"),
             DeliveredCredential("gone", "file", "KEY_FILE"), DeliveredCredential("unset", "env", "UNSET_X"),
             UpstreamCredential("deepl", "api.deepl.com", "Authorization")]
    assert delivered_values(motet, "pg-skills", creds) == [
        {"name": "db_password", "delivery": "env", "env": "PGPASSWORD", "value": "s3cret-value"}]
    assert running_bundle_id(None) is None
    assert delivered_values(type("M", (), {"vault": None})(), "pg-skills", creds[3:]) == []  # nothing to read
    with pytest.raises(RuntimeError, match="no vault"):
        delivered_values(type("M", (), {"vault": None})(), "pg-skills", creds)
