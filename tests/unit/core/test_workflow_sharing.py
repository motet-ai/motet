"""
Motet - Authored workflow sharing tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    An authored (``user.*``) workflow is its author's: personal until its
    author shares it with the project it was registered in, under the
    project's ``workflow_sharing`` setting, each share and unshare recorded
    first. These tests run the builder against the in-process registry
    (``persist=False``) with the audit row captured, and check who lists,
    finds, runs, exports and deletes a workflow, the discovery scope, the
    "Shared by" note and which ``core.workflow_builder`` calls ask the person.

Dependencies:
    - pytest
    - motet.core.workflow.builder: register, share, unregister, export
    - motet.core.workflow.user_catalog: visibility, scope, caller
    - motet.core.tenancy.project_sharing: the setting's values
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

import motet.core.commands.builtin.tool  # noqa: F401
import motet.core.commands.builtin.transform  # noqa: F401

from motet.core.tenancy.project_sharing import ProjectSharing
from motet.core.tools.builtin.math_eval import register as register_math
from motet.core.tools.registry import ToolRegistry
from motet.core.workflow import WorkflowRegistry
from motet.core.workflow import user_catalog as catalog
from motet.core.workflow.builder import author_handle, run_workflow_builder

YAML = """
workflow_id: weekly_report
name: Weekly report
description: Adds two numbers
required_inputs: [topic]
use_for: [tool]
steps:
  calc:
    step_id: calc
    command_type: core.tool_execution
    command_data:
      tool_name: core.math_eval
      parameters:
        expression: "1+1"
    dependencies: []
"""

ADA, BOB = "ada", "bob"
ADA_HERE = catalog.WorkflowCaller(tenant_id="acme", project_id="research", principal_id=ADA)
BOB_HERE = catalog.WorkflowCaller(tenant_id="acme", project_id="research", principal_id=BOB)
BOB_ELSEWHERE = catalog.WorkflowCaller(tenant_id="acme", project_id="legal", principal_id=BOB)
ADA_ELSEWHERE = catalog.WorkflowCaller(tenant_id="acme", project_id="legal", principal_id=ADA)


@pytest.fixture(autouse=True)
def _clean() -> Any:
    yield
    for wf in list(WorkflowRegistry.list_all()):
        if catalog.is_user_workflow_id(wf.workflow_id):
            WorkflowRegistry.unregister(wf.workflow_id)


@pytest.fixture()
def audit(monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    rows: List[tuple] = []
    monkeypatch.setattr("motet.core.audit.events.record_share_action", lambda action, **kw: rows.append(
        (action, kw["subject_kind"], kw["subject_id"], kw["actor_id"], kw["owner_id"], kw["project_id"])))
    return rows


def _run(caller: catalog.WorkflowCaller, *, setting: Optional[ProjectSharing] = ProjectSharing.MEMBERS,
         **kwargs: Any) -> Any:
    registry = ToolRegistry()
    register_math(registry)
    kwargs.setdefault("persist", False)
    kwargs.setdefault("fan_out", False)
    return run_workflow_builder(principal_id=caller.principal_id, tenant_id=caller.tenant_id,
                                project_id=caller.project_id, tool_registry=registry,
                                sharing_for=lambda _t, _p: setting, **kwargs)


def _register(caller: catalog.WorkflowCaller = ADA_HERE, **kwargs: Any) -> str:
    result = _run(caller, mode="register", yaml_text=YAML, **kwargs)
    assert result.ok, result.to_dict()
    return result.data["workflow_id"]


def _visible_ids(caller: catalog.WorkflowCaller) -> set:
    return {w.workflow_id for w in catalog.list_visible_workflows(caller)}


def test_a_registered_workflow_is_personal_in_every_project(audit: List[tuple]) -> None:
    wid = _register()
    assert wid == f"user.{author_handle(ADA)}.weekly_report"
    assert wid in _visible_ids(ADA_HERE) and wid in _visible_ids(ADA_ELSEWHERE)
    assert wid not in _visible_ids(BOB_HERE)
    workflow = WorkflowRegistry.get(wid)
    assert catalog.author_of(workflow) == ADA and catalog.project_of(workflow) == "research"
    assert catalog.share_of(workflow) is None and audit == []
    assert catalog.assert_user_workflow_invokable(wid, ADA_ELSEWHERE).workflow_id == wid
    with pytest.raises(ValueError, match="not visible"):
        catalog.assert_user_workflow_invokable(wid, BOB_HERE)


def test_a_share_reaches_everyone_in_its_project_only(audit: List[tuple]) -> None:
    wid = _register()
    shared = _run(ADA_ELSEWHERE, mode="share", workflow_id=wid, sharer_name="Ada Lovelace")
    assert shared.ok and shared.data == {"workflow_id": wid, "shared": True, "project_id": "research",
                                         "changed": True, "fan_out": {}}
    assert audit == [("workflow.shared", "workflow", wid, ADA, ADA, "research")]
    assert wid in _visible_ids(BOB_HERE) and wid not in _visible_ids(BOB_ELSEWHERE)
    assert catalog.assert_user_workflow_invokable(wid, BOB_HERE).workflow_id == wid

    # Bob's agent sees who shared it; Ada's sees her own workflow without the note.
    bob_tools = {s.name: s for s in WorkflowRegistry.export_canonical_schemas(caller=BOB_HERE)}
    assert bob_tools[f"workflow_{wid}"].description.endswith("steps). Shared by Ada Lovelace.")
    ada_tools = {s.name: s for s in WorkflowRegistry.export_canonical_schemas(caller=ADA_HERE)}
    assert "Shared by" not in ada_tools[f"workflow_{wid}"].description

    again = _run(ADA_HERE, mode="share", workflow_id=wid)
    assert again.ok and again.data["changed"] is False and len(audit) == 1  # nothing changed, nothing recorded

    stopped = _run(ADA_HERE, mode="share", workflow_id=wid, shared=False)
    assert stopped.ok and stopped.data["shared"] is False
    assert audit[-1][0] == "workflow.unshared" and wid not in _visible_ids(BOB_HERE)


def test_the_projects_setting_decides_who_may_share(audit: List[tuple]) -> None:
    wid = _register()
    for setting, admin, allowed in ((ProjectSharing.ADMINS, False, False), (ProjectSharing.ADMINS, True, True),
                                    (ProjectSharing.OFF, True, False)):
        result = _run(ADA_HERE, mode="share", workflow_id=wid, setting=setting, is_admin=admin)
        assert result.ok is allowed, (setting, admin, result.to_dict())
        if not allowed:
            assert [e.code for e in result.errors] == ["share_denied"]
        _run(ADA_HERE, mode="share", workflow_id=wid, shared=False)
    unknown = _run(ADA_HERE, mode="share", workflow_id=wid, setting=None)
    assert [e.code for e in unknown.errors] == ["setting_unknown"]  # a missing projection refuses, retryable
    assert all(row[0] in ("workflow.shared", "workflow.unshared") for row in audit)


def test_turning_the_setting_off_unshares_nothing_and_anyone_permitted_still_stops_it(audit: List[tuple]) -> None:
    wid = _register()
    assert _run(ADA_HERE, mode="share", workflow_id=wid).ok
    assert wid in _visible_ids(BOB_HERE)  # the setting is read at share time only
    refused = _run(BOB_HERE, mode="share", workflow_id=wid, shared=False, setting=ProjectSharing.OFF)
    assert [e.code for e in refused.errors] == ["ownership_denied"]  # Bob sees it, and it is not his
    by_admin = _run(BOB_HERE, mode="share", workflow_id=wid, shared=False, setting=ProjectSharing.OFF,
                    is_admin=True)
    assert by_admin.ok and audit[-1] == ("workflow.unshared", "workflow", wid, BOB, ADA, "research")


def test_only_the_author_shares_and_a_personal_workflow_is_not_found_by_others(audit: List[tuple]) -> None:
    wid = _register()
    for mode in ("share", "export", "unregister"):
        result = _run(BOB_HERE, mode=mode, workflow_id=wid)
        assert [e.code for e in result.errors] == ["not_found"], mode
    assert audit == []


def test_an_admin_deletes_anyones_workflow() -> None:
    wid = _register()
    assert _run(BOB_HERE, mode="unregister", workflow_id=wid, is_admin=True).ok
    assert WorkflowRegistry.get(wid) is None


def test_a_shared_workflow_is_unshared_before_it_is_replaced(audit: List[tuple]) -> None:
    wid = _register()
    assert _run(ADA_HERE, mode="share", workflow_id=wid).ok
    refused = _run(ADA_HERE, mode="register", yaml_text=YAML, replace=True)
    assert [e.code for e in refused.errors] == ["replace_denied"]
    assert _run(ADA_HERE, mode="share", workflow_id=wid, shared=False).ok
    assert _run(ADA_HERE, mode="register", yaml_text=YAML, replace=True).ok


def test_nobody_registers_under_another_authors_handle() -> None:
    wid = _register()
    # Bob cannot name Ada's handle; and whatever he registers is under his own.
    taken = _run(BOB_HERE, mode="register", yaml_text=YAML, workflow_id=wid)
    assert [e.code for e in taken.errors] == ["ownership_denied"]
    assert _register(BOB_HERE) == f"user.{author_handle(BOB)}.weekly_report"


def test_a_share_record_in_the_document_is_dropped(audit: List[tuple]) -> None:
    planted = YAML + "metadata:\n  project_share: {by: ada, at: 1}\n  authored_by_principal_id: bob\n"
    result = _run(ADA_HERE, mode="register", yaml_text=planted)
    assert result.ok, result.to_dict()
    wid = result.data["workflow_id"]
    workflow = WorkflowRegistry.get(wid)
    assert catalog.share_of(workflow) is None and catalog.author_of(workflow) == ADA
    assert wid not in _visible_ids(BOB_HERE) and audit == []


def test_the_discovery_scope_is_the_author_and_once_shared_the_project() -> None:
    wid = _register()
    personal = catalog.scope_for_user_workflow(WorkflowRegistry.get(wid)).scope_keys()
    assert personal == [f"acme:*:*:{ADA}"]
    _run(ADA_HERE, mode="share", workflow_id=wid)
    shared = catalog.scope_for_user_workflow(WorkflowRegistry.get(wid)).scope_keys()
    assert sorted(shared) == sorted([f"acme:*:*:{ADA}", "acme:research:*:*"])


def test_register_and_share_ask_the_person_and_nothing_else_does() -> None:
    from motet.core.tools.builtin import workflow_builder as wb

    registry = ToolRegistry()
    wb.register(registry)
    tool = registry.get("core.workflow_builder")
    asked: Dict[str, bool] = {mode: tool.asks_person_for({"mode": mode})
                              for mode in ("validate", "execute", "register", "share", "unregister", "export")}
    assert asked == {"validate": False, "execute": False, "register": True, "share": True,
                     "unregister": False, "export": False}
    assert tool.asks_person_for({"mode": " Register "})
