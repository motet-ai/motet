"""
Motet - Workflow Builder Unit Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-20

Description:
    Unit tests for ``motet.core.workflow.builder`` — parse, allowlist, the
    author's own ``user.<handle>.`` ids, register/unregister, and fail-closed
    malformed steps. Sharing is in ``test_workflow_sharing.py``.

Dependencies:
    - pytest
    - motet.core.workflow.builder
    - motet.core.tools.registry.ToolRegistry
"""

from __future__ import annotations

from typing import Any

import pytest

# Ensure command types exist for structural validate_workflow.
import motet.core.commands.builtin.tool  # noqa: F401
import motet.core.commands.builtin.transform  # noqa: F401
import motet.core.commands.builtin.memory  # noqa: F401

from motet.core.tools.registry import ToolRegistry
from motet.core.workflow import WorkflowRegistry
from motet.core.workflow.builder import (
    MAX_LOCAL_NAME_LEN,
    author_handle,
    ensure_user_namespace,
    run_workflow_builder,
)

ADA = "user-1"
WID = f"user.{author_handle(ADA)}.competitor_brief"


VALID_YAML = """
workflow_id: competitor_brief
name: Competitor brief
description: Simple math step workflow for builder tests
required_inputs: [topic]
use_for: [tool]
steps:
  calc:
    step_id: calc
    name: Calc
    command_type: core.tool_execution
    command_data:
      tool_name: core.math_eval
      parameters:
        expression: "1+1"
    dependencies: []
"""


@pytest.fixture()
def tool_registry() -> ToolRegistry:
    from motet.core.tools.builtin.math_eval import register as register_math

    reg = ToolRegistry()
    register_math(reg)
    return reg


@pytest.fixture(autouse=True)
def catalog(user_workflow_catalog: Any) -> Any:
    """Every test's saved workflows are an in-memory catalog."""
    return user_workflow_catalog


def test_an_authors_handle_is_short_stable_and_their_own() -> None:
    handle = author_handle(ADA)
    assert len(handle) == 8 and handle == author_handle(f" {ADA} ") and handle != author_handle("user-2")
    assert handle[0].isalnum() and handle == handle.lower()


def test_ensure_user_namespace_names_the_author() -> None:
    wid, errors = ensure_user_namespace("competitor_brief", author_principal_id=ADA)
    assert errors == [] and wid == WID
    assert ensure_user_namespace(WID, author_principal_id=ADA) == (WID, [])  # their own full id stays
    assert ensure_user_namespace("acme.competitor_brief", author_principal_id=ADA)[0] == WID


def test_an_id_naming_another_author_is_refused() -> None:
    for other in (f"user.{author_handle('user-2')}.report", "user.alice.report", "user.acme.report"):
        wid, errors = ensure_user_namespace(other, author_principal_id=ADA)
        assert wid is None and [e.code for e in errors] == ["ownership_denied"]
    assert [e.code for e in ensure_user_namespace("report", author_principal_id=None)[1]] == ["missing_caller"]


def test_the_wire_name_fits_a_providers_64_characters() -> None:
    from motet.core.models.adapters.provider_builtin_tools import tool_canonical_to_wire

    longest = "a" * MAX_LOCAL_NAME_LEN
    wid, errors = ensure_user_namespace(longest, author_principal_id=ADA)
    assert errors == [] and len(tool_canonical_to_wire(f"workflow_{wid}")) == 64
    assert ensure_user_namespace(longest + "a", author_principal_id=ADA)[0] is None


def _run(**kwargs):
    kwargs.setdefault("principal_id", ADA)
    kwargs.setdefault("tenant_id", "acme")
    kwargs.setdefault("project_id", "default")
    return run_workflow_builder(**kwargs)


def test_validate_good_yaml(tool_registry: ToolRegistry) -> None:
    result = _run(
        mode="validate",
        yaml_text=VALID_YAML,
        tool_registry=tool_registry,
    )
    assert result.ok, result.to_dict()
    assert result.data["workflow"]["workflow_id"] == WID
    assert result.data["workflow"]["tool_name"] == f"workflow_{WID}"
    assert result.data["workflow"]["step_count"] == 1


def test_validate_rejects_unknown_tool(tool_registry: ToolRegistry) -> None:
    yaml_text = VALID_YAML.replace("core.math_eval", "core.definitely_missing_tool")
    result = _run(
        mode="validate",
        yaml_text=yaml_text,
        tool_registry=tool_registry,
    )
    assert not result.ok
    assert any(e.code == "unknown_tool" for e in result.errors)


def test_a_handed_back_tool_need_not_be_registered(tool_registry: ToolRegistry) -> None:
    """The client runs a handed-back tool, so the server's registry never has it."""
    yaml_text = VALID_YAML.replace("core.math_eval", "ReadFile").replace(
        "    dependencies: []", "    ownership: handback\n    dependencies: []"
    )
    result = _run(mode="validate", yaml_text=yaml_text, tool_registry=tool_registry)
    assert result.ok, result.to_dict()


def test_validate_rejects_disallowed_command(tool_registry: ToolRegistry) -> None:
    # memory_store is a real command but outside the builder allowlist.
    yaml_text = VALID_YAML.replace("core.tool_execution", "core.memory_store")
    result = _run(
        mode="validate",
        yaml_text=yaml_text,
        tool_registry=tool_registry,
    )
    assert not result.ok
    assert any(e.code == "command_not_allowed" for e in result.errors)


def test_validate_rejects_malformed_step(tool_registry: ToolRegistry) -> None:
    # steps as a list with a non-object entry must fail closed
    result = _run(
        mode="validate",
        workflow_dict={
            "workflow_id": "bad",
            "name": "Bad",
            "steps": ["not-a-step"],
        },
        tool_registry=tool_registry,
    )
    assert not result.ok
    assert any(e.code == "malformed_step" for e in result.errors)


def test_validate_allows_foreach(tool_registry: ToolRegistry) -> None:
    result = _run(
        mode="validate",
        workflow_dict={
            "workflow_id": "looped",
            "name": "Looped",
            "steps": {
                "calc": {
                    "step_id": "calc",
                    "command_type": "core.tool_execution",
                    "command_data": {
                        "tool_name": "core.math_eval",
                        "parameters": {"expression": "1"},
                    },
                    "foreach": "items",
                    "loop_var": "item",
                    "dependencies": [],
                }
            },
        },
        tool_registry=tool_registry,
    )
    assert result.ok, result.to_dict()


def test_register_and_unregister(tool_registry: ToolRegistry, catalog: Any) -> None:
    reg = _run(
        mode="register",
        yaml_text=VALID_YAML,
        tool_registry=tool_registry,
        principal_id="user-1",
        tenant_id="acme",
    )
    assert reg.ok, reg.to_dict()
    wid = reg.data["workflow_id"]
    assert wid in catalog.rows["acme"]
    assert WorkflowRegistry.get(wid) is None  # saved workflows are never in a worker's registry

    # Second register without replace → conflict
    again = _run(
        mode="register",
        yaml_text=VALID_YAML,
        tool_registry=tool_registry,
        principal_id="user-1",
        tenant_id="acme",
    )
    assert not again.ok
    assert any(e.code == "already_exists" for e in again.errors)

    replaced = _run(
        mode="register",
        yaml_text=VALID_YAML,
        replace=True,
        tool_registry=tool_registry,
        principal_id="user-1",
        tenant_id="acme",
    )
    assert replaced.ok, replaced.to_dict()
    assert replaced.data.get("replaced") is True

    hidden = _run(mode="unregister", workflow_id=wid, principal_id="other-user", tenant_id="acme")
    assert not hidden.ok  # another member's personal workflow is not theirs to see
    assert [e.code for e in hidden.errors] == ["not_found"]

    unreg = _run(mode="unregister", workflow_id=wid, principal_id="user-1", tenant_id="acme")
    assert unreg.ok, unreg.to_dict()
    assert unreg.data["unregistered"] is True and wid not in catalog.rows["acme"]


def test_unregister_denies_core_namespace() -> None:
    result = _run(mode="unregister", workflow_id="navigate_screenshot")
    assert not result.ok
    assert any(e.code == "unregister_denied" for e in result.errors)


def test_export_bundle_yaml(tool_registry: ToolRegistry) -> None:
    reg = _run(
        mode="register",
        yaml_text=VALID_YAML,
        tool_registry=tool_registry,
        principal_id="user-1",
        tenant_id="acme",
    )
    assert reg.ok, reg.to_dict()
    exported = _run(
        mode="export",
        workflow_id=reg.data["workflow_id"],
        principal_id="user-1",
        tenant_id="acme",
    )
    assert exported.ok, exported.to_dict()
    assert "workflow_id: competitor_brief" in exported.data["yaml"]
    assert "core.math_eval" in exported.data["yaml"]


def test_register_needs_the_callers_principal_and_tenant(tool_registry: ToolRegistry) -> None:
    for caller in ({"tenant_id": None}, {"principal_id": None}, {"principal_id": None, "tenant_id": None}):
        result = _run(mode="register", yaml_text=VALID_YAML, tool_registry=tool_registry, **caller)
        assert not result.ok
        assert any(e.code == "missing_caller" for e in result.errors)


def test_check_ownership_refuses_a_workflow_nobody_owns() -> None:
    from types import SimpleNamespace

    from motet.core.workflow.builder import check_ownership

    owned = SimpleNamespace(metadata={"authored_by_principal_id": "user-1", "tenant_id": "acme"})
    assert check_ownership(owned, principal_id="user-1", tenant_id="acme") == (True, "")
    for metadata in (None, {}, {"authored_by_principal_id": "user-1"}, {"tenant_id": "acme"}):
        ok, reason = check_ownership(SimpleNamespace(metadata=metadata), principal_id="user-1", tenant_id="acme")
        assert not ok and "no ownership metadata" in reason
    assert not check_ownership(owned, principal_id="user-1", tenant_id=None)[0]
    assert not check_ownership(owned, principal_id=None, tenant_id="acme")[0]
    assert not check_ownership(owned, principal_id="user-2", tenant_id="acme")[0]
    assert not check_ownership(owned, principal_id="user-1", tenant_id="globex")[0]


def test_execute_dry_prepare(tool_registry: ToolRegistry) -> None:
    result = _run(
        mode="execute",
        yaml_text=VALID_YAML,
        context={"topic": "robots"},
        tool_registry=tool_registry,
        execute=False,
    )
    assert result.ok, result.to_dict()
    assert result.data.get("execution_prepared") is True
    assert result.data.get("workflow_steps")


def test_execute_missing_required_inputs(tool_registry: ToolRegistry) -> None:
    result = _run(
        mode="execute",
        yaml_text=VALID_YAML,
        context={},
        tool_registry=tool_registry,
        execute=False,
    )
    assert not result.ok
    assert any(e.code == "missing_required_inputs" for e in result.errors)


def test_tool_run_validate_wrapper(tool_registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.tools.builtin import workflow_builder as wb

    from types import SimpleNamespace

    monkeypatch.setattr(wb, "get_motet_context_optional",
                        lambda: SimpleNamespace(principal_id=ADA, tenant_id="acme", project_id="default"))
    original = wb.run_workflow_builder

    def _wrapped(**kwargs):
        kwargs["tool_registry"] = tool_registry
        return original(**kwargs)

    monkeypatch.setattr(wb, "run_workflow_builder", _wrapped)
    out = wb.run({"mode": "validate", "yaml": VALID_YAML})
    assert out["status"] == "success"
    assert out["result"]["workflow"]["workflow_id"] == WID


def test_validate_rejects_required_inputs_schema_object(tool_registry: ToolRegistry) -> None:
    result = _run(
        mode="validate",
        workflow_dict={
            "workflow_id": "bad_inputs",
            "name": "Bad inputs",
            "required_inputs": {"query": {"type": "string"}},
            "steps": {
                "calc": {
                    "step_id": "calc",
                    "command_type": "core.tool_execution",
                    "command_data": {
                        "tool_name": "core.math_eval",
                        "parameters": {"expression": "1"},
                    },
                    "dependencies": [],
                }
            },
        },
        tool_registry=tool_registry,
    )
    assert not result.ok
    assert any(e.code == "invalid_required_inputs" for e in result.errors)


def test_validate_rejects_foreign_step_shape(tool_registry: ToolRegistry) -> None:
    result = _run(
        mode="validate",
        workflow_dict={
            "workflow_id": "foreign",
            "name": "Foreign",
            "required_inputs": ["query"],
            "steps": {
                "search": {
                    "id": "search",
                    "tool": "core.tool_execution",
                    "params": {"tool_name": "core.math_eval"},
                }
            },
        },
        tool_registry=tool_registry,
    )
    assert not result.ok
    assert any(e.code == "invalid_step_shape" for e in result.errors)


def test_validate_list_steps_reject_id_field(tool_registry: ToolRegistry) -> None:
    result = _run(
        mode="validate",
        workflow_dict={
            "workflow_id": "list_ids",
            "name": "List ids",
            "required_inputs": ["query"],
            "steps": [
                {
                    "id": "calc",
                    "command_type": "core.tool_execution",
                    "command_data": {
                        "tool_name": "core.math_eval",
                        "parameters": {"expression": "1+1"},
                    },
                    "dependencies": [],
                }
            ],
        },
        tool_registry=tool_registry,
    )
    assert not result.ok
    assert any(e.code == "invalid_step_id_field" for e in result.errors)


def test_execute_surfaces_step_failures(tool_registry: ToolRegistry) -> None:
    class _FakeMotet:
        def do(self, _cmd, data=None, **_kwargs):
            return {
                "status": "completed",
                "workflow_id": WID,
                "step_results": {
                    "calc": {
                        "status": "failed",
                        "error": "2 validation errors for TransformData",
                    }
                },
            }

    result = _run(
        mode="execute",
        yaml_text=VALID_YAML,
        context={"topic": "robots"},
        tool_registry=tool_registry,
        motet=_FakeMotet(),
        execute=True,
    )
    assert not result.ok
    assert any(e.code == "step_failed" for e in result.errors)
    assert "calc" in (result.data.get("failed_steps") or {})


def test_execute_accepts_completed_status_without_failures(
    tool_registry: ToolRegistry,
) -> None:
    class _FakeMotet:
        def do(self, _cmd, data=None, **_kwargs):
            return {
                "status": "completed",
                "workflow_id": WID,
                "step_results": {
                    "calc": {"status": "success", "data": {"result": 2}},
                },
            }

    result = _run(
        mode="execute",
        yaml_text=VALID_YAML,
        context={"topic": "robots"},
        tool_registry=tool_registry,
        motet=_FakeMotet(),
        execute=True,
    )
    assert result.ok, result.to_dict()
    assert result.data["result"]["step_results"]["calc"]["status"] == "success"


def test_tool_description_includes_template_and_docs_read_pointer() -> None:
    from motet.core.tools.builtin import workflow_builder as wb
    from motet.core.tools.registry import ToolRegistry

    reg = ToolRegistry()
    wb.register(reg)
    desc = reg.get("core.workflow_builder").description
    assert "validate" in desc and "register" in desc
    assert "core.docs_read" in desc
    assert "workflow-system" in desc
    assert "YAML structure" in desc
    assert "command_type" in desc and "command_data" in desc
    assert "workflow_id: my_workflow" in desc
    assert "mcp_text" in desc
    assert "LIST OF STRINGS" not in desc
    assert "http_get_browser" not in desc


def test_a_step_may_run_another_saved_workflow_its_author_may_run(tool_registry: ToolRegistry) -> None:
    """The nested workflow is read from the tenant's catalog for the author: their own passes, another
    member's personal one does not exist for them."""
    inner = _run(mode="register", yaml_text=VALID_YAML, tool_registry=tool_registry)
    assert inner.ok, inner.to_dict()
    outer_yaml = f"""
workflow_id: weekly_digest
name: Weekly digest
required_inputs: [topic]
steps:
  brief:
    step_id: brief
    command_type: core.tool_execution
    command_data:
      tool_name: workflow_{inner.data["workflow_id"]}
      parameters: {{topic: robots}}
    dependencies: []
"""
    assert _run(mode="validate", yaml_text=outer_yaml, tool_registry=tool_registry).ok
    refused = _run(mode="validate", yaml_text=outer_yaml, tool_registry=tool_registry, principal_id="user-2")
    assert [e.code for e in refused.errors] == ["unknown_workflow"]
