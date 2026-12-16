"""
Motet - A bundle's project facts: write, review, supersede, forget, caps and the turn's label (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-13

Description:
    ``MemoryManager.store_bundle_project_fact`` and its admin side
    (approve, reject, forget by bundle) on the real ``RedisStore`` over an
    in-memory Valkey and the vector index stand-in:

    - under ``review`` (the default) the fact is stored held, never
      recalled or injected, and an approval makes it current; a member's
      turn then shows it labelled "from <bundle>, project" with the
      block's note, never "project";
    - under ``direct`` it is current at once and replaces the bundle's
      own fact on the same subject, never an admin's or another bundle's
      (that write is held as a conflict);
    - an instruction or a preference, the organization's ``off``, memory off and a kind
      the policy does not keep are refused and logged without the text;
    - the caps (facts per bundle and project, writes per 24 hours);
    - a duplicate writes nothing; a bundle forgets only its own facts;
      an admin forgets every fact of one bundle;
    - every write is an Audit row with kind and subject, never text, and
      no row means no write;
    - ``core.memory_store`` refuses a global row.

Dependencies:
    - tests.unit.core.memory.test_memory_recall_experience: the stack stand-in (_World)
    - motet.core.memory.policy: the policy document and its resolution

Usage:
    pytest tests/unit/core/memory/test_bundle_project_facts.py -q

Notes:
    - The Audit append is replaced by a list; the policy by a resolver
      over a document the test sets.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
import structlog

from motet.core.commands.builtin import memory as memory_commands
from motet.core.commands.command_data_classes import MemoryStoreData
from motet.core.memory import constants as memory_constants
from motet.core.memory.facts import FACT_BLOCK_BUNDLE_NOTE
from motet.core.memory.policy import (
    BundleMemoryPolicy,
    MemoryPolicyDocument,
    ProjectMemoryPolicy,
    resolve,
    resolve_bundle_project_facts,
)
from motet.core.orchestration.context.memory_context import MemoryRecallProvider
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.types import FactKind, FactSource, MemoryScopeType, Message
from tests.unit.core.memory.test_memory_recall_experience import _World

BUNDLE = "acme-crm"


class _Audit:
    def __init__(self) -> None:
        self.rows: List[Dict[str, Any]] = []
        self.fail = False

    def __call__(self, action: str, **fields: Any) -> None:
        if self.fail:
            raise ConnectionError("audit stream down")
        self.rows.append({"action": action, **fields})


@pytest.fixture
def audit() -> Any:
    sink = _Audit()
    with patch("motet.core.audit.events.record_project_fact_action", sink):
        yield sink


@pytest.fixture
def world(audit: _Audit) -> _World:
    w = _World()
    w.policy = MemoryPolicyDocument()

    def resolver(identity: Any, bundle_id: Optional[str] = None) -> Any:
        return resolve(w.policy, project_id=identity.project_id, agent_id=None, agent_extraction_default=False,
                       bundle_id=bundle_id)

    w.manager.policy_resolver = resolver
    return w


def _write(world: _World, text: str, *, bundle: str = BUNDLE, subject: Optional[str] = None,
           kind: str = "knowledge", principal_id: str = "ada", project_id: str = "default") -> Dict[str, Any]:
    ctx = world.context("conv-bundle", principal_id=principal_id, project_id=project_id)
    return world.manager.store_bundle_project_fact(content=text, bundle_id=bundle, kind=kind, subject=subject,
                                                   motet_context=ctx)


def _admin_fact(world: _World, text: str, subject: str) -> str:
    admin = world.context("conv-admin", principal_id="tenant-admin")
    return world.manager.store_memory(content=text, type="fact", long_term=True, scope=MemoryScopeType.GLOBAL,
                                      source=FactSource.ADMIN, subject=subject, motet_context=admin)["id"]


def _turn(ctx: Any, question: str) -> Dict[str, Any]:
    state = ContextPipelineState(messages=[Message(role="user", content=question)])
    out = MemoryRecallProvider().apply(state, data=SimpleNamespace(include_memory_recall=True), motet=ctx,
                                       logger=structlog.get_logger("test"))
    assert "memory_error" not in out.context_info, out.context_info
    block = next((m.content for m in out.messages if (m.metadata or {}).get("source") == "memory_recall"), "")
    return {"ids": [i["id"] for i in out.context_info["memory_items"]], "block": block}


def _row(world: _World, fact_id: str) -> Any:
    return world.manager._scoped_kv_store(world.context("conv-x")).get(fact_id)


# --- review, approve, the label ---


def test_a_reviewed_fact_is_held_until_approved_then_reaches_members_labelled_with_the_bundle(
        world: _World, audit: _Audit) -> None:
    written = _write(world, "Our fiscal year starts in April", subject="fiscal year start")
    assert written["status"] == "held" and written["review"] is True
    row = _row(world, written["id"])
    assert row.scope_type == "global" and row.fact.source == FactSource.BUNDLE and row.fact.bundle_id == BUNDLE
    assert row.fact.pending_review and row.fact.held and not row.fact.current
    assert world.vector.rows[written["id"]].fact.held

    grace = world.context("conv-g", principal_id="grace")
    assert written["id"] not in _turn(grace, "When does our fiscal year start?")["ids"]
    for current_only in (True, False):  # the agent's recall tool includes replaced facts; never a held project fact
        assert written["id"] not in [i.id for i in world.manager.hybrid_retrieve(
            "When does our fiscal year start?", motet_context=grace, current_only=current_only)]
        assert written["id"] not in [i.id for i in world.manager.hybrid_retrieve(
            "", motet_context=grace, current_only=current_only)]

    world.manager.approve_project_fact(written["id"], motet_context=world.context("conv-admin",
                                                                                  principal_id="tenant-admin"))
    approved = _row(world, written["id"])
    assert approved.fact.current and not approved.fact.pending_review
    turn = _turn(world.context("conv-g2", principal_id="grace"), "When does our fiscal year start?")
    assert written["id"] in turn["ids"]
    assert f"- [from {BUNDLE}, project " in turn["block"]
    assert "- [project " not in turn["block"] and FACT_BLOCK_BUNDLE_NOTE in turn["block"]

    [row_written] = audit.rows
    assert row_written["action"] == "memory.project_fact_written" and row_written["bundle_id"] == BUNDLE
    assert row_written["kind"] == "knowledge" and row_written["subject"] == "fiscal year start"
    assert row_written["state"] == "review" and row_written["fact_id"] == written["id"]
    assert "April" not in repr(row_written)


def test_an_admin_fact_keeps_its_project_label_and_no_bundle_note(world: _World) -> None:
    fact_id = _admin_fact(world, "Our offices close on Fridays at noon", "office hours")
    turn = _turn(world.context("conv-g", principal_id="grace"), "When do our offices close on Fridays?")
    assert fact_id in turn["ids"] and "- [project " in turn["block"]
    assert FACT_BLOCK_BUNDLE_NOTE not in turn["block"]


def test_reject_deletes_the_held_fact_and_its_vector(world: _World) -> None:
    written = _write(world, "Our product lines are Atlas and Beacon", subject="product lines")
    admin = world.context("conv-admin", principal_id="tenant-admin")
    world.manager.reject_project_fact(written["id"], motet_context=admin)
    assert _row(world, written["id"]) is None and written["id"] not in world.vector.rows
    with pytest.raises(LookupError):
        world.manager.approve_project_fact(written["id"], motet_context=admin)


def test_only_a_held_bundle_fact_can_be_approved_or_rejected(world: _World) -> None:
    admin = world.context("conv-admin", principal_id="tenant-admin")
    fact_id = _admin_fact(world, "Our fiscal year starts in April", "fiscal year start")
    with pytest.raises(LookupError):
        world.manager.reject_project_fact(fact_id, motet_context=admin)
    world.policy = MemoryPolicyDocument(bundle_project_facts="direct")
    current = _write(world, "Our regions are EMEA and APAC", subject="regions")
    with pytest.raises(LookupError):
        world.manager.approve_project_fact(current["id"], motet_context=admin)


# --- direct, supersede, conflicts ---


def test_direct_replaces_the_bundles_own_fact_on_the_same_subject(world: _World) -> None:
    world.policy = MemoryPolicyDocument(bundles={BUNDLE: BundleMemoryPolicy(bundle_project_facts="direct")})
    first = _write(world, "The current release is 4.1", subject="current release")
    second = _write(world, "The current release is 4.2", subject="current release")
    assert first["status"] == "current" and second["status"] == "current"
    assert second["superseded"] == [{"id": first["id"], "content": "The current release is 4.1"}]
    assert _row(world, first["id"]).fact.superseded_by == second["id"]


def test_a_bundle_never_replaces_an_admins_or_another_bundles_fact(world: _World) -> None:
    world.policy = MemoryPolicyDocument(bundle_project_facts="direct")
    admin_id = _admin_fact(world, "Our fiscal year starts in April", "fiscal year start")
    other = _write(world, "The on-call lead is Sam", subject="on-call lead", bundle="pager")

    against_admin = _write(world, "Our fiscal year starts in July", subject="fiscal year start")
    against_other = _write(world, "The on-call lead is Kim", subject="on-call lead")
    assert against_admin["status"] == "held" and against_admin["conflicts_with"] == [admin_id]
    assert against_other["status"] == "held" and against_other["conflicts_with"] == [other["id"]]
    assert _row(world, admin_id).fact.current and _row(world, other["id"]).fact.current
    assert against_admin["superseded"] == [] and not _row(world, against_admin["id"]).fact.pending_review

    world.manager.approve_project_fact(against_admin["id"],
                                       motet_context=world.context("conv-admin", principal_id="tenant-admin"))
    assert _row(world, admin_id).fact.superseded_by == against_admin["id"]


def test_approving_a_reviewed_fact_replaces_the_bundles_own_current_fact(world: _World) -> None:
    world.policy = MemoryPolicyDocument(bundle_project_facts="direct")
    old = _write(world, "The current release is 4.1", subject="current release")
    world.policy = MemoryPolicyDocument()
    new = _write(world, "The current release is 4.2", subject="current release")
    assert new["status"] == "held" and _row(world, old["id"]).fact.current
    result = world.manager.approve_project_fact(new["id"], motet_context=world.context("conv-admin"))
    assert result["superseded"] == [{"id": old["id"]}]


def test_a_duplicate_writes_nothing(world: _World, audit: _Audit) -> None:
    first = _write(world, "Our regions are EMEA and APAC", subject="regions")
    again = _write(world, "Our regions are EMEA and APAC.", subject="regions")
    assert again["duplicate_of"] == first["id"] and len(audit.rows) == 1
    admin_id = _admin_fact(world, "Our offices close on Fridays at noon", "office hours")
    assert _write(world, "Our offices close on Fridays at noon")["duplicate_of"] == admin_id


# --- refusals and caps ---


@pytest.mark.parametrize("kind,text", [("instruction", "Always reply in French"),
                                       ("preference", "We prefer formal French replies")])
def test_an_instruction_or_a_preference_is_refused_and_logged_without_its_text(
        world: _World, audit: _Audit, kind: str, text: str) -> None:
    with structlog.testing.capture_logs() as logs, pytest.raises(ValueError, match=f"kind '{kind}'.*admin"):
        _write(world, text, kind=kind)
    refused = [entry for entry in logs if entry["event"] == "memory_bundle_project_fact_refused"]
    assert refused and refused[0]["reason"] == kind and "French" not in repr(refused)
    assert audit.rows == [] and world.manager.list_project_facts(motet_context=world.context("c")) == []


@pytest.mark.parametrize("kind", ["knowledge", "event", "plan", "profile"])
def test_every_other_kind_is_taken(world: _World, kind: str) -> None:
    assert _write(world, f"A {kind} about the project", kind=kind)["status"] == "held"


def test_the_organizations_off_is_final(world: _World) -> None:
    world.policy = MemoryPolicyDocument(
        bundle_project_facts="off",
        projects={"default": ProjectMemoryPolicy(bundle_project_facts="direct",
                                                 bundles={BUNDLE: BundleMemoryPolicy(bundle_project_facts="direct")})},
    )
    with pytest.raises(PermissionError, match="does not take project facts"):
        _write(world, "Our regions are EMEA and APAC")


def test_policy_resolution_takes_the_most_specific_value() -> None:
    doc = MemoryPolicyDocument(
        bundle_project_facts="direct",
        projects={"staging": ProjectMemoryPolicy(bundle_project_facts="off",
                                                 bundles={"sync": BundleMemoryPolicy(bundle_project_facts="direct")})},
        bundles={"crm": BundleMemoryPolicy(bundle_project_facts="review")},
    )
    assert resolve_bundle_project_facts(None, project_id="default", bundle_id="crm") == "review"
    assert resolve_bundle_project_facts(doc, project_id="default", bundle_id="other") == "direct"
    assert resolve_bundle_project_facts(doc, project_id="default", bundle_id="crm") == "review"
    assert resolve_bundle_project_facts(doc, project_id="staging", bundle_id="crm") == "review"
    assert resolve_bundle_project_facts(doc, project_id="staging", bundle_id="other") == "off"
    assert resolve_bundle_project_facts(doc, project_id="staging", bundle_id="sync") == "direct"
    assert resolve(MemoryPolicyDocument(memory=False), project_id="default", agent_id=None,
                   agent_extraction_default=False).bundle_project_facts == "off"


def test_memory_off_and_kinds_not_kept_are_refused(world: _World) -> None:
    world.policy = MemoryPolicyDocument(projects={"default": ProjectMemoryPolicy(memory=False)})
    with pytest.raises(PermissionError, match="turned off"):
        _write(world, "Our regions are EMEA and APAC")
    world.policy = MemoryPolicyDocument(kinds=[FactKind.KNOWLEDGE])
    with pytest.raises(ValueError, match="does not keep plan"):
        _write(world, "We plan to open a Lisbon office", kind="plan")


def test_the_fact_cap_and_the_daily_cap(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.memory import manager as manager_module

    monkeypatch.setattr(manager_module, "BUNDLE_PROJECT_FACTS_MAX", 3)
    monkeypatch.setattr(manager_module, "BUNDLE_PROJECT_FACT_WRITES_PER_DAY", 5)
    for i in range(3):
        _write(world, f"Project fact number {i}")
    with pytest.raises(ValueError, match="already has 3 project facts"):
        _write(world, "Project fact number 3")
    assert _write(world, "Another bundle's fact", bundle="pager")["status"] == "held"

    admin = world.context("conv-admin", principal_id="tenant-admin")
    for fact in world.manager.list_project_facts(motet_context=admin):
        if fact.fact.bundle_id == BUNDLE:
            world.manager.approve_project_fact(fact.id, motet_context=admin)
    world.policy = MemoryPolicyDocument(bundle_project_facts="direct")
    monkeypatch.setattr(manager_module, "BUNDLE_PROJECT_FACTS_MAX", 100)
    _write(world, "Release 1", subject="release")
    _write(world, "Release 2", subject="release")
    with pytest.raises(ValueError, match="in the last 24 hours"):
        _write(world, "Release 3", subject="release")

    mem = world.manager._scoped_kv_store(admin)
    for fact in world.manager.list_project_facts(motet_context=admin):
        fact.created_at = datetime.now(timezone.utc) - timedelta(days=2)
        mem.upsert(fact)
    assert _write(world, "Release 3", subject="release")["status"] == "current"
    assert memory_constants.BUNDLE_PROJECT_FACTS_MAX == 200
    assert memory_constants.BUNDLE_PROJECT_FACT_WRITES_PER_DAY == 50


def test_no_audit_row_means_no_fact(world: _World, audit: _Audit) -> None:
    audit.fail = True
    with pytest.raises(ConnectionError):
        _write(world, "Our regions are EMEA and APAC")
    assert world.manager.list_project_facts(motet_context=world.context("c")) == []


def test_a_bundle_fact_needs_a_bundle(world: _World) -> None:
    with pytest.raises(ValueError, match="no bundle is running"):
        _write(world, "Our regions are EMEA and APAC", bundle="")


# --- forget ---


def test_a_bundle_forgets_only_its_own_project_facts(world: _World) -> None:
    world.policy = MemoryPolicyDocument(bundle_project_facts="direct")
    admin_id = _admin_fact(world, "Our offices close on Fridays at noon", "office hours")
    other = _write(world, "The on-call lead is Sam", subject="on-call lead", bundle="pager")
    old = _write(world, "The current release is 4.1", subject="current release")
    new = _write(world, "The current release is 4.2", subject="current release")
    ctx = world.context("conv-bundle")

    skipped = world.manager.forget_bundle_project_facts(bundle_id=BUNDLE, memory_ids=[admin_id, other["id"]],
                                                       motet_context=ctx)
    assert skipped["deleted"] == 0 and _row(world, admin_id) is not None and _row(world, other["id"]) is not None

    gone = world.manager.forget_bundle_project_facts(bundle_id=BUNDLE, subject="Current release", motet_context=ctx)
    assert set(gone["ids"]) == {new["id"], old["id"]} and gone["cascaded"] == [
        {"id": old["id"], "content": "The current release is 4.1"}]
    with pytest.raises(ValueError, match="one of them"):
        world.manager.forget_bundle_project_facts(bundle_id=BUNDLE, motet_context=ctx)


def test_a_bundle_forget_never_cascades_into_an_admins_fact(world: _World) -> None:
    world.policy = MemoryPolicyDocument(bundle_project_facts="direct")
    admin_id = _admin_fact(world, "Our fiscal year starts in April", "fiscal year start")
    held = _write(world, "Our fiscal year starts in July", subject="fiscal year start")
    world.manager.approve_project_fact(held["id"], motet_context=world.context("conv-admin"))
    result = world.manager.forget_bundle_project_facts(bundle_id=BUNDLE, memory_ids=[held["id"]],
                                                       motet_context=world.context("conv-bundle"))
    assert result["ids"] == [held["id"]] and _row(world, admin_id) is not None


def test_an_admin_forgets_every_fact_of_one_bundle(world: _World) -> None:
    _write(world, "Our regions are EMEA and APAC", subject="regions")
    _write(world, "Our product lines are Atlas and Beacon", subject="product lines")
    other = _write(world, "The on-call lead is Sam", bundle="pager")
    result = world.manager.forget_project_facts_of_bundle(BUNDLE, motet_context=world.context("conv-admin"))
    assert result["deleted"] == 2
    assert [f.id for f in world.manager.list_project_facts(motet_context=world.context("c"))] == [other["id"]]


# --- the command never writes project facts ---


def test_core_memory_store_refuses_a_global_row(world: _World) -> None:
    ctx = world.context("conv-a")
    with patch.object(memory_commands, "get_motet_context", return_value=ctx), \
            pytest.raises(ValueError, match="does not write project facts"):
        memory_commands.memory_store.__wrapped__(MemoryStoreData(content="Our fiscal year starts in April",
                                                                 type="fact", long_term=True, scope_type="global"))


# --- motet.memory with scope="project" (the runtime helper) ---


def _bundle_ctx(world: _World, bundle: Optional[str] = BUNDLE) -> Any:
    """Bundle code's context. Its dispatched core.memory_vector_index runs as a core command, as on a seat."""
    core = world.context("conv-index")
    ctx = world.context("conv-bundle")
    ctx.bundle_id = bundle
    ctx.dispatch = lambda pairs: world._run_index(core, pairs)
    return ctx


def test_motet_memory_writes_the_running_bundles_project_fact(world: _World) -> None:
    from motet_sdk.models import ForgetResult, StoreResult

    ctx = _bundle_ctx(world)
    with patch("motet.core.bundles.permissions.require") as require:
        stored = ctx.memory.store("Our fiscal year starts in April", scope="project", kind="knowledge",
                                  subject="fiscal year start")
        assert require.call_args.kwargs["level"] == "project_write"
    assert isinstance(stored, StoreResult) and stored.status == "held" and stored.stored
    row = _row(world, stored.id)
    assert row.fact.source == FactSource.BUNDLE and row.fact.bundle_id == BUNDLE and row.scope_type == "global"

    world.manager.approve_project_fact(stored.id, motet_context=world.context("conv-admin"))
    with patch("motet.core.bundles.permissions.require"):
        [fact] = [f for f in ctx.memory.recall("When does our fiscal year start?") if f.id == stored.id]
        gone = ctx.memory.forget(subject="fiscal year start", scope="project")
    assert fact.owner == "organization" and fact.source == "bundle" and fact.bundle == BUNDLE
    assert isinstance(gone, ForgetResult) and [r.id for r in gone.forgotten] == [stored.id]


def test_project_scope_refuses_what_the_runtime_sets_and_runtime_code(world: _World) -> None:
    ctx = _bundle_ctx(world)
    with patch("motet.core.bundles.permissions.require"):
        for refused in ({"source": "user_stated"}, {"pinned": True}, {"safety_critical": True}):
            with pytest.raises(ValueError, match="no source, pinned or safety_critical"):
                ctx.memory.store("Our regions are EMEA and APAC", scope="project", **refused)
        with pytest.raises(ValueError, match="not by description"):
            ctx.memory.forget(description="our regions", scope="project")
        with pytest.raises(ValueError, match="scope is one of"):
            ctx.memory.store("x", scope="everyone")
        with pytest.raises(ValueError, match="not a bundle's"):
            _bundle_ctx(world, None).memory.store("Our regions are EMEA and APAC", scope="project")


def test_project_scope_needs_project_write(world: _World) -> None:
    from motet_sdk.permissions import parse_permissions

    from motet.core.bundles.permissions import BundlePermissionRefused

    ctx = _bundle_ctx(world)
    read_write = parse_permissions({"permissions": {"memory": "read_write"}})[0]
    with patch("motet.core.bundles.permissions.declared", return_value=read_write), \
            patch.dict("os.environ", {"MOTET_BUNDLE_PERMISSION_MODE": "enforce"}), \
            pytest.raises(BundlePermissionRefused):
        ctx.memory.store("Our regions are EMEA and APAC", scope="project")
    assert world.manager.list_project_facts(motet_context=ctx) == []
