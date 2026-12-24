"""
Motet - Tests for who can use a command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    A core command carries an ``open_to`` level, ``INTERNAL`` unless it says
    otherwise. These tests
    hold the levels (every seat, tenant and deployment command is internal,
    and the commands open to members and to authors are the ones listed
    here) and hold
    each place that turns a written name into a command to them: the
    execute route, a schedule, a workflow step, an agent's turn hook and a
    bundle's code, and the publish check that reports the last three before
    a bundle is installed. A scan finds any new place that looks a command
    up by a name it was given.

Dependencies:
    - motet.core.commands.open_to: the levels and the check
    - motet.core.commands.command_type_registry: the real registry
    - motet.core.workers.components: the platform's commands

Usage:
    pytest tests/unit/core/commands/test_open_to.py -q

Notes:
    - Nothing is dispatched: each place is asked for its refusal only.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Set
from unittest.mock import Mock

import pytest

from motet.core.commands.command_type_registry import (
    CommandImplementationType, CommandRegistration, command_type_registry,
)
from motet.core.commands.open_to import OpenTo, open_to_refusal, schedule_target_refusal

pytestmark = pytest.mark.unit

MOTET = Path(__file__).resolve().parents[4] / "motet"

# Opening a command to members is a decision: any signed-in person runs it with any data they like.
MEMBER_COMMANDS = {
    f"core.{name}" for name in (
        "agent_list", "agent_turn", "artifact_share", "complexity_analysis", "context_analysis",
        "conversation_analysis", "conversation_clear", "conversation_get", "conversation_register",
        "conversation_rename", "conversation_search", "conversation_start", "conversations_list",
        "create_artifact",
        "image_generation", "intent_analysis", "memory_forget", "memory_recall", "memory_store",
        "embedding_generation", "model_inference", "model_list", "model_stream", "preview_wake",
        "rag_retrieve_context", "tone_analysis", "tool_discovery", "tool_execution", "tool_list", "transform",
        "user_profile_analysis", "workflow_execution", "workflow_list", "workflow_runs_list",
    )
}

# Opening a command to authors is a decision too: a member's own workflow step runs it as that member, so each
# of these reaches only the caller's own files, memory, conversation, paused turn or run, and schedules.
AUTHOR_COMMANDS = {
    f"core.{name}" for name in (
        "agent_loop", "derive_office_embedded_images", "derive_pdf_page_images", "derive_upload_image",
        "derive_upload_text", "derive_video_transcript", "derive_video_visuals", "finalize_turn",
        "memory_after_turn", "memory_extract", "memory_index_exchange", "memory_summarize",
        "memory_vector_index", "ocr_embedded_image", "ocr_image_page", "page_context",
        "prepare_artifact_index", "prepare_context", "resume_agent_turn", "resume_subagent", "resume_workflow",
        "schedule", "schedule_change", "schedule_list", "workflow_run_control",
    )
}


def _core() -> Dict[str, CommandRegistration]:
    """The core commands Motet ships (not one a test registered under ``core.``)."""
    from motet.core.commands.distributed import DistributedCommand

    DistributedCommand._ensure_commands_registered()

    def _ships(registration: CommandRegistration) -> bool:
        impl = registration.implementation
        return str(getattr(getattr(impl, "_original_function", None) or impl, "__module__", "")).startswith("motet.")

    return {name: reg for name, reg in command_type_registry.get_all_registrations().items()
            if name.startswith("core.") and _ships(reg)}


def _marked(level: OpenTo) -> Set[str]:
    return {name for name, reg in _core().items() if reg.open_to is level}


INTERNAL = sorted(_marked(OpenTo.INTERNAL))


def test_the_commands_open_to_members_are_the_ones_decided() -> None:
    assert _marked(OpenTo.MEMBERS) == MEMBER_COMMANDS


def test_the_commands_open_to_authors_are_the_ones_decided() -> None:
    assert _marked(OpenTo.AUTHORS) == AUTHOR_COMMANDS


def test_a_command_that_acts_for_the_whole_organization_is_internal() -> None:
    # core.provider_key_check calls out with the organization's staged model key. It checks the
    # organization and not the person, so only Motet's own code sends it.
    assert "core.provider_key_check" in INTERNAL


def test_what_the_platform_does_is_internal() -> None:
    from motet.core.workers.components import PLATFORM_COMMANDS

    # Scheduling is the platform's to carry out and an author's to ask for.
    assert PLATFORM_COMMANDS - set(INTERNAL) == {"core.schedule", "core.schedule_change", "core.schedule_list"}
    # They run the command named inside them.
    assert {"core.gather", "core.map", "core.event_handler_invoke"} <= set(INTERNAL)


def _registration(name: str, **stated: Any) -> CommandRegistration:
    return CommandRegistration(command_type=name, implementation=lambda: None,
                               implementation_type=CommandImplementationType.DECORATOR_BASED, **stated)


def test_a_core_command_that_states_no_level_is_internal() -> None:
    unstated = _registration("core.something_new")
    assert unstated.open_to is OpenTo.INTERNAL
    for needs in (OpenTo.AUTHORS, OpenTo.MEMBERS):
        assert "internal" in str(open_to_refusal(unstated, needs=needs))


def test_a_bundles_command_is_stored_as_open_to_members_whatever_it_states() -> None:
    for stated in ({}, {"open_to": OpenTo.INTERNAL}, {"open_to": OpenTo.AUTHORS}):
        registration = _registration("shop.sync", **stated)
        assert registration.open_to is OpenTo.MEMBERS
        for needs in (OpenTo.AUTHORS, OpenTo.MEMBERS):
            assert open_to_refusal(registration, needs=needs) is None


def test_every_core_command_has_one_of_the_three_levels() -> None:
    assert {reg.open_to for reg in _core().values()} == set(OpenTo)
    assert [level.value for level in OpenTo] == ["internal", "authors", "members"]  # narrowest first


def test_authors_is_narrower_than_members() -> None:
    authors = _core()["core.finalize_turn"]
    assert open_to_refusal(authors, needs=OpenTo.AUTHORS) is None
    assert "core.finalize_turn" in str(open_to_refusal(authors, needs=OpenTo.MEMBERS))
    assert open_to_refusal(_core()["core.agent_turn"], needs=OpenTo.AUTHORS) is None


# --- each place, for every internal command ---


@pytest.mark.parametrize("name", INTERNAL)
def test_a_member_cannot_execute_an_internal_command(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from motet.core.types import Principal
    from motet.interfaces.api.shared.auth import get_current_principal
    from motet.interfaces.api.v1.commands import router

    sent = Mock()
    monkeypatch.setattr("motet.core.workers.global_invoker.execute_command", sent)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        id="ada", roles=["tenant-admin"], tenant_id="acme")
    response = TestClient(app).post(f"/api/v1/commands/{name}/execute", json={"data": {}})
    assert response.status_code == 403 and name in response.json()["detail"]
    sent.assert_not_called()


@pytest.mark.parametrize("name", INTERNAL)
def test_a_schedule_cannot_run_an_internal_command(name: str) -> None:
    assert "cannot be scheduled" in str(schedule_target_refusal(name))


@pytest.mark.parametrize("name", INTERNAL)
def test_a_workflow_step_cannot_run_an_internal_command(name: str) -> None:
    from motet.core.workflow.utils import step_command

    for written in (name, name.removeprefix("core.")):
        with pytest.raises(ValueError, match="cannot be a workflow step"):
            step_command(written)


@pytest.mark.parametrize("name", INTERNAL)
def test_a_turn_hook_cannot_run_an_internal_command(name: str) -> None:
    from motet.core.orchestration.turn.hook_resolve import (
        HookRefusedError,
        resolve_hook_implementation,
        validate_turn_hooks,
    )

    with pytest.raises(HookRefusedError, match=name):  # when the agent is loaded
        validate_turn_hooks(SimpleNamespace(after_finalize=[name]))
    # When the hook runs; a refused finalize is not replaced by the default one.
    for slot in ("context_inject", "finalize"):
        with pytest.raises(HookRefusedError, match=name):
            resolve_hook_implementation(name, slot=slot)


def _bundle_call(monkeypatch: pytest.MonkeyPatch, method: str, params: Dict[str, Any]) -> Any:
    """Serve one call from a bundle's code whose manifest allows everything; returns Motet's side of it."""
    from motet.core.bundles.process.servicer import CallServicer
    from motet.core.commands.context.helpers import MotetCommandsHelper

    motet = Mock(metadata={}, last_metadata=None)
    motet.commands = MotetCommandsHelper(motet)
    for verb in ("do", "maybe", "join", "apply", "dispatch"):
        getattr(motet, verb).return_value = ({}, None) if verb == "maybe" else []
    monkeypatch.setattr(CallServicer, "_check_upcall", lambda self, method, params: None)
    CallServicer(motet, session=Mock(), call_id="c1")._serve(method, params)
    return motet


@pytest.mark.parametrize("name", INTERNAL)
def test_a_bundles_code_cannot_run_an_internal_command(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    child = {"command": name, "data": {}}
    for method, params in (
        ("commands.run", {"command_type": name, "data": {}}),
        ("compose.do", child),
        ("compose.maybe", child),
        ("compose.apply", {"command": name, "inputs": [{}]}),
        ("compose.join", {"commands": [child]}),
        ("compose.dispatch", {"commands": [child]}),
    ):
        with pytest.raises(PermissionError, match=name):
            _bundle_call(monkeypatch, method, params)


def test_a_bundles_join_and_apply_still_run_what_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    child = {"command": "core.model_list", "data": {}}
    _bundle_call(monkeypatch, "compose.join", {"commands": [child, child]}).join.assert_called_once()
    _bundle_call(monkeypatch, "compose.apply",
                 {"command": "core.model_list", "inputs": [{}, {}]}).apply.assert_called_once()


# --- publishing a bundle ---

MANIFEST = b"name: shop\nnamespace: shop\nversion: 1.0.0\ntype: app\npermissions: {commands: [%s]}\n"


def _published(**files: bytes) -> List[str]:
    from motet.core.bundles.bundle_lint import _lint_core_command_names

    named = {path.replace("__", "/") + ".yaml": content for path, content in files.items()}
    return [f"{e.file}: {e.message}" for e in _lint_core_command_names({"manifest.yaml": MANIFEST % b"", **named})]


def test_publishing_reports_each_internal_name_the_bundle_writes() -> None:
    from motet.core.bundles.bundle_lint import _lint_core_command_names

    [listed] = _lint_core_command_names({"manifest.yaml": MANIFEST % b"core.map, core.create_artifact, 'core.*'"})
    assert "core.map is internal" in listed.message
    [step] = _published(workflows__nightly=b"steps:\n  fan: {command_type: gather, command_data: {}}\n")
    assert step.startswith("workflows/nightly.yaml: step fan: core.gather is internal")
    [step] = _published(workflows__nightly=b"steps:\n  - {step_id: fan, command_type: core.map}\n")
    assert "step fan: core.map" in step
    [hook] = _published(agents__agents=b"agents:\n  - {agent_id: a, turn_hooks: {after_finalize: [core.gather]}}\n")
    assert "agent a turn_hooks: core.gather" in hook


def test_publishing_accepts_what_an_author_may_write() -> None:
    assert _published(
        workflows__nightly=b"steps:\n  a: {command_type: agent_loop}\n  b: {command_type: shop.sync}\n",
        agents__agents=b"agents:\n  - {agent_id: a, turn_hooks: {finalize: core.finalize_turn}}\n",
    ) == []


# --- a new place that takes a name ---

# The files that look a command up by a name held in a variable, each with why the name is checked or is not
# one a person wrote. A new one needs that reason, or the check (``open_to_refusal``).
LOOKUPS = {
    "motet/core/bundles/process/servicer.py": "bundle code: checked",
    "motet/core/bundles/tenant_proxies.py": "whether a bundle's proxy is registered",
    "motet/core/commands/builtin/schedule.py": "a schedule when it is made: checked",
    "motet/core/commands/command_type_registry.py": "the registry itself",
    "motet/core/commands/concurrency.py": "core.map, which is internal",
    "motet/core/commands/context/composition.py": "Motet's own composition, after a bundle's name was checked",
    "motet/core/commands/context/helpers.py": "motet.commands: bundle code reaches it through the servicer",
    "motet/core/commands/distributed_serialization.py": "a worker rebuilding a command already sent",
    "motet/core/commands/open_to.py": "a schedule's target: checked",
    "motet/core/orchestration/turn/hook_resolve.py": "a turn hook: checked",
    "motet/core/tools/builtin/command_describe.py": "describes a command; runs nothing",
    "motet/core/tools/fd_indexing.py": "indexes commands for discovery; runs nothing",
    "motet/core/workers/schedule_tasks.py": "a schedule when it fires: checked",
    "motet/core/workflow/utils.py": "a workflow step: checked",
    "motet/interfaces/api/shared/lifecycle_dispatch.py": "the seat and tenant routes' own constants",
    "motet/interfaces/api/v1/commands.py": "the execute route: checked; its listings run nothing",
}


def test_every_place_that_looks_a_command_up_by_name_is_known() -> None:
    found: Set[str] = set()
    for path in MOTET.rglob("*.py"):
        if "node_modules" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if "command_type_registry" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
                    and "command_type_registry" in ast.unparse(node.func.value)
                    and node.args and isinstance(node.args[0], (ast.Name, ast.Attribute, ast.Call))
                    and not ast.unparse(node.args[0]).endswith(".__command_type__")):
                found.add(path.relative_to(MOTET.parent).as_posix())
    assert found == set(LOOKUPS), "a place looks a command up by name: check it with open_to_refusal, or say why not"
