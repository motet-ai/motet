"""
Motet - SDK Permission Policy Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    ``motet_sdk.permissions`` is the one permission policy: the seat's
    runtime, the linter and the local runtime stand-in call it. Covered: it
    imports nothing of the runtime, the checks answer from an explicit block
    (globs, ``depends_on``, levels with ``own``), the core command mapping
    (agents default to ``core.default``, a conversation is the bundle's own
    only when it is the calling command's), ``namespace_of`` (the first segment
    of a dotted name unless it is in ``RESERVED_NAMESPACES``, which the
    manifest check shares), and the runtime's checks refuse
    with the SDK's answers for the block a worker reads from the manifest.
    A core tool that reaches a governed area (``TOOL_AREAS``: memory,
    conversations, artifacts, models, agents and credentials, a named
    target read from the call) needs that area on every path: the tool,
    the dispatcher's target, the command, the upcalls; the runtime's tools
    helper, conversation search and memory proxy hold bundle code to the
    same block. The tools bundle code never runs (``BUNDLE_REFUSED_TOOLS``)
    are refused whatever the block says, and in ``log`` mode too.

Dependencies:
    - motet_sdk.permissions: the policy under test
    - motet.core.bundles.permissions: the runtime's checks

Usage:
    pytest tests/unit/sdk/test_sdk_permissions.py -q
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from motet_sdk import permissions as policy
from motet_sdk.models import ConversationSearchResult

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
MANIFEST = {
    "name": "sales",
    "namespace": "sales",
    "depends_on": ["crm"],
    "permissions": {
        "tools": ["core.web_*"], "agents": ["core.default"], "credentials": ["github"],
        "memory": "read", "conversations": "own", "models": "infer",
    },
}


def test_the_policy_imports_nothing_of_the_runtime() -> None:
    code = ("import sys, motet_sdk.permissions; "
            "bad = [m for m in sys.modules if m == 'motet' or m.startswith('motet.')]; "
            "print(bad); sys.exit(1 if bad else 0)")
    ran = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env={"PYTHONPATH": str(REPO_ROOT / "motet-sdk" / "src")})
    assert ran.returncode == 0, ran.stdout + ran.stderr


def _one_bundle_per_namespace(block: policy.Permissions) -> policy.Permissions:
    """The installed catalog of these tests: each namespace's names are served by a bundle named like it."""
    from dataclasses import replace

    from motet_sdk.bundle_types import namespace_of

    return replace(block, resolve=lambda name: namespace_of(name) or None)


def test_checks_answer_from_the_block_they_are_given() -> None:
    block, problems = policy.parse_permissions(MANIFEST)
    block = _one_bundle_per_namespace(block)
    assert problems == []
    assert policy.refusal("sales", "tools", name="core.web_search", permissions=block) is None
    assert "core.device_file_read" in policy.refusal("sales", "tools", name="core.device_file_read", permissions=block)
    # Its own parts and another bundle's through depends_on.
    assert policy.refusal("sales", "commands", name="sales.lookup", permissions=block) is None
    assert policy.refusal("sales", "commands", name="crm.find", permissions=block) is None
    assert "depends_on" in policy.refusal("sales", "commands", name="erp.find", permissions=block)
    # Levels: read covers read only; own covers the bundle's own.
    assert policy.refusal("sales", "memory", level="read", permissions=block) is None
    assert "memory read_write" in policy.refusal("sales", "memory", level="read_write", permissions=block)
    assert policy.refusal("sales", "conversations", level="read_write", own=True, permissions=block) is None
    assert policy.refusal("sales", "conversations", level="read", own=False, permissions=block)
    # Runtime code is never refused.
    assert policy.refusal("", "credentials", name="anything", permissions=policy.EMPTY) is None
    assert policy.refusal("core", "credentials", name="anything", permissions=policy.EMPTY) is None


@pytest.mark.parametrize(
    "name, namespace",
    [
        ("sales.lookup", "sales"),                  # two parts
        ("sales.reports.weekly", "sales"),          # three parts: still the first segment's
        ("plan-mode.get_plan", "plan-mode"),
        ("core.web_search", ""),
        ("mcp.github.list_issues", ""),
        ("workflow.research", ""),
        ("user.acme.brief", ""),
        ("motet_admin.get_worker_summary", ""),
        ("system.anything", ""),
        ("bare_name", ""),
        ("sales.", ""),
        (".lookup", ""),
        ("", ""),
    ],
)
def test_namespace_of_is_the_first_segment_unless_reserved(name: str, namespace: str) -> None:
    from motet_sdk.bundle_types import namespace_of

    assert namespace_of(name) == namespace


def test_every_reserved_first_segment_has_no_namespace() -> None:
    from motet_sdk.bundle_types import namespace_of

    assert {"core", "mcp", "workflow", "user", "motet_admin"} <= policy.RESERVED_NAMESPACES
    for head in policy.RESERVED_NAMESPACES:
        assert namespace_of(f"{head}.x") == ""
        assert namespace_of(f"{head}.x.y") == ""


def test_the_manifest_refuses_the_reserved_names() -> None:
    from motet_sdk.bundle_types import RESERVED_NAMESPACES, name_problem, namespace_problem

    assert RESERVED_NAMESPACES is policy.RESERVED_NAMESPACES
    for name in ("core", "mcp", "workflow", "webhook", "user", "system"):
        assert "reserved" in name_problem({"name": name, "type": "tools"})
        assert "reserved" in name_problem({"name": name, "type": "mcp"})
        assert "reserved" in namespace_problem(name)
    assert name_problem({"name": "sales", "type": "tools"}) == ""


def test_a_name_resolves_to_the_bundle_that_serves_it_not_its_namespace() -> None:
    block, _ = policy.parse_permissions({"name": "sales-app", "namespace": "sales", "depends_on": ["sales-tools"]})
    served = {"sales.lookup": "sales-tools", "sales.report": "sales-data", "sales.assistant": "sales-app"}
    from dataclasses import replace

    block = replace(block, resolve=served.get)
    assert policy.refusal("sales-app", "tools", name="sales.lookup", permissions=block) is None
    assert policy.refusal("sales-app", "agents", name="sales.assistant", permissions=block) is None
    # A namespace never grants access by itself: another bundle of it needs depends_on.
    assert "sales-data" in policy.refusal("sales-app", "commands", name="sales.report", permissions=block)
    # A name in its own namespace that no installed bundle serves is its own.
    assert policy.refusal("sales-app", "commands", name="sales.new", permissions=block) is None


def test_a_reserved_namespace_is_judged_by_the_block_not_depends_on() -> None:
    block, _ = policy.parse_permissions({"name": "sales", "namespace": "sales", "permissions": {"workflows": ["user.*"]}})
    block = _one_bundle_per_namespace(block)
    assert policy.refusal("sales", "workflows", name="user.acme.brief", permissions=block) is None
    assert "depends_on" not in policy.refusal("sales", "tools", name="motet_admin.get_worker_summary",
                                              permissions=block)
    assert "depends_on" in policy.refusal("sales", "tools", name="crm.reports.weekly", permissions=block)


def test_core_commands_map_to_the_areas_the_helpers_reach() -> None:
    block, _ = policy.parse_permissions(MANIFEST)
    refuse = lambda cmd, data=None, conv="": policy.command_refusal(  # noqa: E731
        "sales", cmd, data, permissions=block, conversation_id=conv)
    assert refuse("core.agent_turn", {}) is None  # core.default is declared
    assert "agents 'other.agent'" in refuse("core.agent_turn", {"agent_id": "other.agent"})
    assert refuse("core.model_inference") is None
    assert refuse("core.tool_list") is None
    assert "tools 'core.device_file_read'" in refuse("core.tool_execution", SimpleNamespace(tool_name="core.device_file_read"))
    assert refuse("core.memory_recall") is None
    assert "memory read_write" in refuse("core.memory_store")
    assert refuse("core.conversation_clear", {"conversation_id": "c1"}, conv="c1") is None
    assert refuse("core.conversation_clear", {"conversation_id": "c2"}, conv="c1")
    assert "schedules manage" in refuse("core.schedule")
    assert "commands 'core.create_artifact'" in refuse("core.create_artifact")


def test_lint_problems_name_the_bad_entries() -> None:
    problems = policy.permission_problems({"permissions": {"tool": ["x"], "memory": "write", "agents": "core.default"}})
    assert any("unknown area 'tool'" in p for p in problems)
    assert any("permissions.memory is one of none, read, read_write" in p for p in problems)
    assert any("permissions.agents is a list of names" in p for p in problems)


def test_the_runtime_answers_with_the_policy_for_the_manifest_on_the_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import yaml

    from motet.core.bundles import bundle_reload
    from motet.core.bundles import permissions as runtime
    from motet.core.commands.context import state

    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
    (tmp_path / "sales").mkdir()
    (tmp_path / "sales" / "manifest.yaml").write_text(yaml.safe_dump(MANIFEST))
    runtime._declared_cache.clear()
    monkeypatch.delenv(runtime.MODE_ENV, raising=False)
    block, _ = policy.parse_permissions(MANIFEST)
    assert runtime.declared("sales") == block

    def refused(check, *args, **kwargs):
        try:
            check(*args, **kwargs)
        except runtime.BundlePermissionRefused as exc:
            return str(exc)
        return None

    monkeypatch.setattr(state, "running_bundle_id", lambda _motet: "sales")
    motet = SimpleNamespace(conversation_id="c1")
    for area, kwargs in (("tools", {"name": "core.device_file_read"}), ("memory", {"level": "read_write"}),
                         ("credentials", {"name": "github"})):
        assert refused(runtime.require, motet, area, **kwargs) == policy.refusal(
            "sales", area, permissions=block, **kwargs)
    for cmd, data in (("core.agent_turn", {"agent_id": "x.y"}), ("core.conversation_clear", {"conversation_id": "c1"}),
                      ("core.schedule", None)):
        assert refused(runtime.require_command, motet, cmd, data) == policy.command_refusal(
            "sales", cmd, data, permissions=block, conversation_id="c1")


def test_a_core_tool_that_reaches_memory_or_conversations_needs_that_area_too() -> None:
    wide, _ = policy.parse_permissions({"name": "sales", "namespace": "sales", "permissions": {"tools": ["*"], "conversations": "own"}})
    tool = lambda name, params=None: policy.tool_refusal("sales", name, params, permissions=wide)  # noqa: E731

    assert tool("core.web_search") is None
    area, reason = tool("core.conversation_search", {"query": "boat"})
    assert area == "conversations" and "conversations read" in reason and "conversations: own" in reason
    assert tool("core.memory_recall")[0] == "memory"
    assert "memory read_write" in tool("core.memory_store")[1] and "memory read_write" in tool("core.memory_forget")[1]
    # The dispatcher is judged as its target, in any form a model writes it.
    for target in ("core.conversation_search", "core__conversation_search", "functions.core.conversation_search"):
        assert tool("core.tool_call", {"tool_name": target, "parameters": {"query": "boat"}})[0] == "conversations"
    assert tool("core.tool_call", {"tool_name": "core.web_search"}) is None
    assert "workflows 'research'" in tool("core.tool_call", {"tool_name": "workflow_research"})[1]
    # Every path to it: the command by handle, the tool command, and the upcalls.
    by_command = lambda cmd, data=None: policy.command_refusal("sales", cmd, data, permissions=wide)  # noqa: E731
    assert "conversations read" in by_command("core.conversation_search", {"query": "boat"})
    assert "conversations read" in by_command("core.tool_execution", SimpleNamespace(
        tool_name="core.conversation_search", parameters={"query": "boat"}))
    assert "conversations read" in by_command("core.tool_execution", {
        "tool_name": "core.tool_call", "parameters": {"tool_name": "core.conversation_search"}})
    upcall = lambda method, params: policy.upcall_refusal("sales", method, params, permissions=wide)  # noqa: E731
    assert upcall("tools.execute", {"name": "core.conversation_search", "params": {"query": "x"}})[0] == "conversations"
    assert upcall("tools.execute", {"name": "core.memory_store", "params": {}})[0] == "memory"
    assert "conversations read" in upcall("conversations.search", {"query": "boat"})[1]

    granted, _ = policy.parse_permissions({"name": "sales", "namespace": "sales", "permissions": {
        "tools": ["core.conversation_search", "core.memory_*"], "conversations": "read", "memory": "read_write"}})
    for name in ("core.conversation_search", "core.memory_recall", "core.memory_store", "core.memory_forget"):
        assert policy.tool_refusal("sales", name, {}, permissions=granted) is None
    assert policy.upcall_refusal("sales", "conversations.search", {"query": "boat"}, permissions=granted) is None
    # The area alone does not name the tool.
    assert policy.tool_refusal("sales", "core.tool_call", {"tool_name": "core.conversation_search"},
                               permissions=granted)[0] == "tools"


def test_every_core_tool_that_reaches_a_governed_area_needs_it() -> None:
    wide, _ = policy.parse_permissions({"name": "sales", "namespace": "sales", "permissions": {"tools": ["*"], "artifacts": "own"}})
    tool = lambda name, params=None: policy.tool_refusal("sales", name, params, permissions=wide)  # noqa: E731

    for name in ("core.artifact_read", "core.artifact_view", "core.search_artifacts"):
        area, reason = tool(name, {"artifact_id": "a1"})
        assert area == "artifacts" and "artifacts read" in reason and "artifacts: own" in reason
    # The workspace shells read their inputs (any artifact) and store their outputs (a put, which own covers).
    for shell in ("core.code_shell", "core.skill_shell"):
        assert tool(shell, {"command": "ls"}) is None
        assert tool(shell, {"command": "ls", "output_paths": ["out.txt"]}) is None
        assert tool(shell, {"command": "ls", "input_artifacts": [{"artifact_id": "a1"}]})[0] == "artifacts"
    # Image generation spends model budget, then stores the images.
    assert "models infer" in tool("core.image_generation", {"prompt": "a fox"})[1]
    reader, _ = policy.parse_permissions({"name": "sales", "namespace": "sales", "permissions": {"tools": ["*"], "models": "infer",
                                                                            "artifacts": "read"}})
    assert "artifacts read_write of its own" in policy.tool_refusal(
        "sales", "core.image_generation", {"prompt": "a fox"}, permissions=reader)[1]
    # Editing reads the source images (any artifact the person can read), which own does not cover.
    maker, _ = policy.parse_permissions({"name": "sales", "namespace": "sales", "permissions": {
        "tools": ["*"], "models": "infer", "artifacts": "own"}})
    assert policy.tool_refusal("sales", "core.image_generation", {"prompt": "a fox"}, permissions=maker) is None
    edit = {"prompt": "as a cartoon", "source_image_artifact_ids": ["a1"]}
    area, reason = policy.tool_refusal("sales", "core.image_generation", edit, permissions=maker)
    assert area == "artifacts" and "artifacts read" in reason
    # By handle the command is judged the same way when it names source images.
    by_handle, _ = policy.parse_permissions({"name": "sales", "namespace": "sales", "permissions": {
        "commands": ["core.image_generation"], "artifacts": "own"}})
    assert policy.command_refusal("sales", "core.image_generation", {"prompt": "a fox"}, permissions=by_handle) is None
    assert "artifacts read" in policy.command_refusal(
        "sales", "core.image_generation", {"prompt": "x", "input_image_artifact_ids": ["a1"]}, permissions=by_handle)
    # Agents by the id the call names; a spawn's children run as core.subagent.
    assert "agents 'core.default'" in tool("core.handoff", {"agent_id": "core.default", "message": "hi"})[1]
    assert tool("core.handoff", {"agent_id": "sales.reviewer", "message": "hi"}) is None  # its own agent
    assert "agents 'core.subagent'" in tool("core.spawn_agents", {"tasks": ["a", "b"]})[1]
    # Credentials by the service the call names; listing every service needs them all.
    assert "credentials 'github'" in tool("core.lockbox_ask", {"service_id": "github"})[1]
    assert "credentials '*'" in tool("core.lockbox_list", {})[1]
    # A search that names a model spends it; one that does not searches without a model.
    assert "models infer" in tool("core.web_search", {"query": "x", "provider": "openai"})[1]
    assert "models infer" in tool("core.web_search", {"query": "x", "model_name": "gpt-4o-mini"})[1]
    # Tools that reach nothing governed stay judged by ``tools`` alone.
    for name in ("core.web_search", "core.current_time", "core.docs_read", "core.agents_list"):
        assert tool(name, {}) is None
    # The workspace file and process tools reach the workspace only, never artifacts.
    for name in ("core.code_file_read", "core.code_file_write", "core.code_file_edit", "core.skill_file_read",
                 "core.skill_file_write", "core.skill_file_edit", "core.code_process", "core.skill_process", "core.code_preview"):
        assert tool(name, {"path": "a.txt", "action": "list"}) is None, name

    granted, _ = policy.parse_permissions({"name": "sales", "namespace": "sales", "permissions": {
        "tools": ["core.*"], "artifacts": "read_write", "models": "infer", "agents": ["core.default", "core.subagent"],
        "credentials": ["github"]}})
    for name, params in (("core.artifact_read", {"artifact_id": "a1"}), ("core.image_generation", {"prompt": "x"}),
                         ("core.image_generation", {"prompt": "x", "source_image_artifact_ids": ["a1"]}),
                         ("core.handoff", {"agent_id": "core.default"}), ("core.spawn_agents", {"tasks": ["a", "b"]}),
                         ("core.skill_shell", {"input_artifacts": [{"artifact_id": "a1"}], "output_paths": ["o"]}),
                         ("core.code_shell", {"input_artifacts": [{"artifact_id": "a1"}], "output_paths": ["o"]}),
                         ("core.lockbox_ask", {"service_id": "github"})):
        assert policy.tool_refusal("sales", name, params, permissions=granted) is None, name
    assert policy.tool_refusal("sales", "core.lockbox_list", {}, permissions=granted)[0] == "credentials"
    # Every path: the dispatcher's target with its parameters, the tool command by handle, the upcall.
    assert "agents 'core.default'" in tool("core.tool_call", {"tool_name": "core__handoff",
                                                              "parameters": {"agent_id": "core.default"}})[1]
    assert "artifacts read" in policy.command_refusal("sales", "core.tool_execution", {
        "tool_name": "core.artifact_read", "parameters": {"artifact_id": "a1"}}, permissions=wide)
    assert policy.upcall_refusal("sales", "tools.execute", {"name": "core.spawn_agents", "params": {}},
                                 permissions=wide)[0] == "agents"


def test_bundle_code_never_runs_the_schedule_builder_logout_or_admin_tools() -> None:
    everything, _ = policy.parse_permissions({"name": "sales", "namespace": "sales", "permissions": {
        "tools": ["*"], "schedules": "manage", "workflows": ["*"], "credentials": ["*"]}})
    for name, area in (("core.schedule_command", "schedules"), ("core.manage_schedule", "schedules"),
                       ("core.scheduled_commands_list", "schedules"), ("core.workflow_builder", "workflows"),
                       ("core.lockbox_remove", "credentials"), ("motet_admin.get_worker_summary", "tools")):
        refused = policy.tool_refusal("sales", name, {}, permissions=everything)
        assert refused is not None and refused[0] == area and "may not run the tool" in refused[1], name
        assert policy.bundle_refused_tool("sales", "core.tool_call", {"tool_name": name})[0] == area
    assert "motet.schedules" in policy.bundle_refused_tool("sales", "core.schedule_command")[1]
    assert policy.tool_refusal("sales", "core.lockbox_list", {}, permissions=everything) is None
    # Runtime code runs them; the policy names nothing else.
    assert policy.bundle_refused_tool("core", "core.schedule_command") is None
    assert policy.bundle_refused_tool(None, "motet_admin.get_worker_summary") is None
    assert policy.bundle_refused_tool("sales", "core.web_search") is None


def test_the_runtime_refuses_a_never_run_tool_in_log_mode_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import yaml

    from motet.core.bundles import bundle_reload
    from motet.core.bundles import permissions as runtime
    from motet.core.commands.context import state

    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
    (tmp_path / "sales").mkdir()
    (tmp_path / "sales" / "manifest.yaml").write_text(yaml.safe_dump(
        {"name": "sales", "namespace": "sales", "permissions": {"tools": ["*"]}}))
    runtime._declared_cache.clear()
    monkeypatch.setenv(runtime.MODE_ENV, runtime.MODE_LOG)
    monkeypatch.setattr(state, "running_bundle_id", lambda _motet: "sales")
    motet = SimpleNamespace(conversation_id="c1")

    runtime.require_tool(motet, "core.artifact_read", {"artifact_id": "a1"})  # logged, goes on
    for call in (lambda: runtime.require_tool(motet, "core.schedule_command", {}),
                 lambda: runtime.require_tool(motet, "core.tool_call", {"tool_name": "core__manage_schedule"}),
                 lambda: runtime.require_command(motet, "core.tool_execution",
                                                 {"tool_name": "core.schedule_command", "parameters": {}})):
        with pytest.raises(runtime.BundlePermissionRefused) as refused:
            call()
        assert refused.value.area == "schedules"


def test_the_runtime_holds_tools_and_the_memory_proxy_to_the_block(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import yaml

    from motet.core.bundles import bundle_reload
    from motet.core.bundles import permissions as runtime
    from motet.core.commands.context import state
    from motet.core.commands.context.helpers import MotetConversationsHelper, MotetMemoryHelper, MotetToolsHelper

    monkeypatch.setattr(bundle_reload, "PLUGIN_ROOT", tmp_path)
    (tmp_path / "sales").mkdir()
    (tmp_path / "sales" / "manifest.yaml").write_text(yaml.safe_dump(
        {"name": "sales", "namespace": "sales", "permissions": {"tools": ["*"], "memory": "read_write"}}))
    runtime._declared_cache.clear()
    monkeypatch.delenv(runtime.MODE_ENV, raising=False)
    monkeypatch.setattr(state, "running_bundle_id", lambda _motet: "sales")
    manager = SimpleNamespace(search_conversations=lambda *a, **k: {"results": []}, hybrid_retrieve=lambda **k: [])
    motet = SimpleNamespace(conversation_id="c1", task_id="", _worker_context={"memory_manager": manager})

    with pytest.raises(runtime.BundlePermissionRefused) as refused:
        MotetToolsHelper(motet, registry=SimpleNamespace()).execute("core.conversation_search", {"query": "boat"})
    assert refused.value.area == "conversations"
    with pytest.raises(runtime.BundlePermissionRefused) as refused:
        MotetConversationsHelper(motet).search("boat")
    assert refused.value.area == "conversations"
    # The manager checks nothing, so bundle code never reaches it through motet.memory.
    with pytest.raises(AttributeError, match="bundle code uses store, recall and forget"):
        MotetMemoryHelper(motet).search_conversations
    with pytest.raises(AttributeError):
        MotetMemoryHelper(motet).hybrid_retrieve

    monkeypatch.setattr(state, "running_bundle_id", lambda _motet: None)  # runtime code
    assert MotetMemoryHelper(motet).hybrid_retrieve is manager.hybrid_retrieve
    assert MotetConversationsHelper(motet).search("boat") == ConversationSearchResult()


# --- a person's own entry: no manifest grants one ---

SIGN_IN = "oauth:tokens:google_workspace:acme:default:ada"
LOCKBOX_ENTRY = "lockbox:entry:github:acme:_all:ada"


@pytest.mark.parametrize("declared", [["*"], ["oauth:tokens:*", "lockbox:entry:*"], [SIGN_IN, LOCKBOX_ENTRY], []],
                         ids=["star", "glob", "exact", "undeclared"])
def test_no_manifest_grants_a_persons_sign_in_or_lockbox_entry(declared: list) -> None:
    """The answer is the same whatever ``credentials`` names: the policy refuses the id before it reads the
    manifest, and says what to use instead."""
    from motet_sdk.vault_ids import person_entry_refusal, vault_platform_refusal

    permissions, problems = policy.parse_permissions({"permissions": {"credentials": declared}})
    assert problems == []
    for name, what in ((SIGN_IN, "a person's sign-in"), (LOCKBOX_ENTRY, "a person's Lockbox entry")):
        reason = policy.refusal("sales", "credentials", name=name, permissions=permissions)
        assert reason == (
            f"bundle 'sales' may not read credentials {name!r}: {what} is that person's own and is never read as "
            "a shared credential, whatever its manifest declares; to act as the person at the service, call an "
            "MCP server's tool or use motet.lockbox.use(), each only when the person has allowed it")
        assert policy.upcall_refusal("sales", "vault.get_shared_credential", {"call": "c1", "credential_key": name},
                                     permissions=permissions) == ("credentials", reason)
        for upcall in ("vault.get_api_key", "vault.get_bearer_token"):
            refused = policy.upcall_refusal("sales", upcall, {"call": "c1", "service_name": name},
                                            permissions=permissions)
            assert refused is not None and "is that person's own" in refused[1], upcall
        # What motet.vault raises for it, for every method, reads and writes alike.
        for method, verb in (("get_shared_credential", "read"), ("get_credential", "read"),
                             ("store_credential", "change"), ("delete_credential", "change")):
            message = vault_platform_refusal(method, name)
            assert message == person_entry_refusal(method, name)
            assert message is not None and message.startswith(f"motet.vault.{method}() cannot {verb} {name!r}: {what}")
            assert "call an MCP server's tool" in message
    # A shared credential the manifest names still reads, and runtime code is not judged by a manifest.
    named, _ = policy.parse_permissions({"permissions": {"credentials": ["github"]}})
    assert policy.refusal("sales", "credentials", name="github", permissions=named) is None
    assert policy.refusal("core", "credentials", name=SIGN_IN, permissions=permissions) is None
    assert person_entry_refusal("get_shared_credential", "github_oauth_tokens") is None  # a shared row's name


def test_the_runtime_and_the_sdk_name_a_persons_entries_by_one_copy_of_the_ids() -> None:
    from motet.core.security import lockbox
    from motet_sdk import vault_ids

    assert lockbox.SIGN_IN_PREFIX == vault_ids.PERSON_SIGN_IN_CREDENTIAL_PREFIX == "oauth:tokens:"
    assert lockbox.TOKEN_ENTRY_PREFIX == vault_ids.LOCKBOX_ENTRY_CREDENTIAL_PREFIX == "lockbox:entry:"
    assert vault_ids.is_person_entry_credential(lockbox.sign_in_vault_id("linear", "acme", "ada", "research"))
    assert vault_ids.is_person_entry_credential(lockbox.entry_vault_id("github", "acme", "ada"))
    assert not vault_ids.is_person_entry_credential("oauth:client_credentials:google_workspace")
