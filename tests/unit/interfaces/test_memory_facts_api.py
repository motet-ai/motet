"""
Motet - Memories API fact routes (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    The fact routes the Chat Explorer Memory panel and Manage › Memory use,
    over HTTP against the in-memory stack of the recall experience test:

    - a person lists, adds, edits (supersede) and forgets (cascade) their
      own facts, never another person's, and turns extraction off for a
      conversation of theirs; a fact added in the third or the first
      person is stored in the second ("You live in Lisbon", "You are
      vegetarian"), a project fact as written;
    - a tenant admin sees counts and metadata without text; reading text
      is the View, which writes an Audit row with the reason first and
      fails without it; export and an admin forget are audited too; a
      member is refused every admin route;
    - an admin writes and forgets project facts, which reach another
      person's turn, and which the person's list shows as their
      organization's (read-only);
    - "don't remember this chat" works on a new chat before its first
      turn; a held fact is listed and the person's confirm makes it
      current; memory unavailable reads as a product message;
    - an instruction says whether every chat applies it (``every_turn``),
      and confirming an inferred one applies it;
    - a tenant admin sets the memory policy (audited first) and reads what
      it resolves to for a project and agent.

Dependencies:
    - httpx (ASGI transport), motet.interfaces.http.create_app
    - tests.unit.core.memory.test_memory_recall_experience: _World (stores and vector stand-in)

Usage:
    pytest tests/unit/interfaces/test_memory_facts_api.py -q

Notes:
    - Vector indexing a route asks for runs inline (the dispatcher is
      replaced); Audit rows are captured from ``record_api_action``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest
import structlog

from motet.core.config import Config
from motet.core.orchestration.context.memory_context import MemoryRecallProvider
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.types import Message
from motet.interfaces.http import create_app
from tests.unit.core.memory.test_memory_recall_experience import TENANT, _World


class _Api:
    def __init__(self, world: _World, monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> None:
        from motet.interfaces.api.shared import memory_facts

        self.world = world
        self.audit: List[Dict[str, Any]] = []
        self.audit_fails = False
        memory_records["tenant"].seed(TENANT, "default")
        for name, value in (("MOTET_JWT_JWKS_URL", ""), ("MOTET_JWT_PUBLIC_KEY_PEM", ""), ("MOTET_API_KEY", ""),
                            ("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")):
            monkeypatch.setenv(name, value)
        world.stack.memory_manager = world.manager
        monkeypatch.setattr("motet.interfaces.api.v1.memories._stack_for_principal",
                            lambda _principal: (Config(), world.stack))
        real_identity = memory_facts.memory_identity

        def _identity(**kwargs: Any) -> Any:
            identity = real_identity(**kwargs)
            ctx = world.context("api", project_id=identity.project_id, principal_id=identity.principal_id)
            identity.dispatch = lambda pairs: world._run_index(ctx, pairs)
            return identity

        monkeypatch.setattr("motet.interfaces.api.v1.memories.memory_identity", _identity)

        def _record(envelope: Dict[str, Any], *, strict: bool = False) -> None:
            if self.audit_fails:
                raise ConnectionError("valkey down")
            self.audit.append({**envelope, "strict": strict})

        monkeypatch.setattr("motet.core.audit.events.record_api_action", _record)
        monkeypatch.setattr("motet.core.conversations.registry._client", lambda: world.redis)
        self.owners: Dict[str, str] = {}

        def _authorize(*, project_id: str, tenant_id: str, principal_id: str, conversation_id: str,
                       bind_if_unclaimed: bool = True) -> str:
            from motet.core.conversations.ownership import ConversationAccessDenied

            owner = self.owners.get(conversation_id)
            if owner is None and bind_if_unclaimed:
                owner = self.owners[conversation_id] = principal_id
            if owner != principal_id:
                raise ConversationAccessDenied("Conversation access denied", conversation_id=conversation_id,
                                               principal_id=principal_id, owner_principal_id=owner)
            return owner

        monkeypatch.setattr("motet.core.conversations.ownership.authorize_conversation_access_sync", _authorize)
        monkeypatch.setattr("motet.core.workers.core_events.publish_core_event", lambda *a, **k: None)
        monkeypatch.setattr("motet.interfaces.api.v1.memories._drop_due_summary", lambda *a, **k: None)

    def call(self, method: str, path: str, *, person: str = "ada", roles: str = "user",
             json: Optional[Dict[str, Any]] = None, params: Optional[Dict[str, Any]] = None) -> httpx.Response:
        headers = {"X-Principal-Id": person, "X-Tenant-Id": TENANT, "X-Project-Id": "default", "X-Roles": roles}

        async def _go() -> httpx.Response:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test",
                                         timeout=30) as client:
                return await client.request(method, f"/api/v1/memories{path}", headers=headers, json=json,
                                            params=params)

        return asyncio.run(_go())


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch, memory_records: Dict[str, Any]) -> _Api:
    return _Api(_World(), monkeypatch, memory_records)


def _add(api: _Api, text: str, *, person: str = "ada", **fields: Any) -> Dict[str, Any]:
    response = api.call("POST", "/facts", person=person, json={"text": text, **fields})
    assert response.status_code == 200, response.text
    return response.json()


# --- a person's own facts ---


def test_a_person_adds_lists_edits_and_forgets_their_facts(api: _Api) -> None:
    boston = _add(api, "I live in Boston", kind="profile", subject="home city")["fact"]
    assert boston["source"] == "user_stated" and boston["status"] == "current" and boston["text"] == "You live in Boston"
    lisbon = _add(api, "I live in Lisbon", kind="profile", subject="home city")
    assert lisbon["superseded"] == [{"id": boston["id"], "content": "You live in Boston"}]
    assert lisbon["fact"]["id"] in api.world.vector.rows  # indexed before the response

    listed = api.call("GET", "/facts").json()
    assert {f["id"]: f["status"] for f in listed["facts"]} == {boston["id"]: "superseded",
                                                               lisbon["fact"]["id"]: "current"}
    assert [f["id"] for f in api.call("GET", "/facts", params={"include_superseded": "false"}).json()["facts"]] == [
        lisbon["fact"]["id"]
    ]

    edited = api.call("PATCH", f"/facts/{lisbon['fact']['id']}", json={"text": "I live in Porto"}).json()
    assert edited["fact"]["text"] == "You live in Porto" and edited["fact"]["supersedes"] == [lisbon["fact"]["id"]]
    assert api.call("PATCH", f"/facts/{boston['id']}", json={"pinned": True}).status_code == 400

    forgotten = api.call("DELETE", f"/facts/{edited['fact']['id']}").json()
    assert forgotten["deleted"] == 3
    assert {c["id"] for c in forgotten["cascaded"]} == {boston["id"], lisbon["fact"]["id"]}
    assert api.call("GET", "/facts").json()["facts"] == []


def test_a_fact_added_in_the_third_or_first_person_is_written_to_the_person(api: _Api) -> None:
    mine = _add(api, "The user lives in Lisbon", kind="profile", subject="home city")["fact"]
    assert mine["text"] == "You live in Lisbon"
    # Typed in the first person in the Memory panel: read back to the person, and the same fact
    # as the second-person one extraction writes.
    diet = _add(api, "I'm vegetarian", kind="preference", subject="diet")["fact"]
    assert diet["text"] == "You are vegetarian"
    again = api.call("POST", "/facts", json={"text": "You are vegetarian", "kind": "preference", "subject": "diet"})
    assert again.json()["duplicate_of"] == diet["id"]

    project = api.call("POST", "/facts/project", person="admin", roles="tenant-admin",
                       json={"text": "The user base is mostly in Europe", "subject": "user base"})
    assert project.status_code == 200, project.text
    assert project.json()["fact"]["text"] == "The user base is mostly in Europe"


def test_a_person_never_reaches_another_persons_fact(api: _Api) -> None:
    grace = _add(api, "I am vegan", person="grace")["fact"]

    assert api.call("PATCH", f"/facts/{grace['id']}", json={"text": "I eat meat"}).status_code == 404
    assert api.call("DELETE", f"/facts/{grace['id']}").status_code == 404
    assert api.call("GET", "/facts").json()["facts"] == []
    assert [f["id"] for f in api.call("GET", "/facts", person="grace").json()["facts"]] == [grace["id"]]


def test_dont_remember_this_chat_sets_the_flag_on_the_persons_conversation(api: _Api) -> None:
    from motet.core.conversations.registry import (
        memory_extraction_enabled_sync,
        register_or_touch_conversation_sync,
    )
    from unittest.mock import patch

    with patch("motet.core.workers.core_events.publish_core_event"):
        register_or_touch_conversation_sync("default", TENANT, "ada", "conv-1", title="Chat")

    assert api.call("PUT", "/conversations/conv-1/extraction", json={"enabled": False}).json() == {
        "conversation_id": "conv-1", "memory_extraction": False}
    assert memory_extraction_enabled_sync("default", TENANT, "ada", "conv-1") is False
    assert api.call("PUT", "/conversations/conv-1/extraction", person="grace",
                    json={"enabled": False}).status_code == 404
    api.call("PUT", "/conversations/conv-1/extraction", json={"enabled": True})
    assert memory_extraction_enabled_sync("default", TENANT, "ada", "conv-1") is True


def test_dont_remember_can_be_set_on_a_new_chat_before_its_first_turn(api: _Api) -> None:
    """G113: the switch works before the first message; the chat is claimed for the person and listed."""
    from motet.core.conversations.registry import list_conversations_sync, memory_extraction_enabled_sync

    response = api.call("PUT", "/conversations/conv-new/extraction",
                        json={"enabled": False, "agent_id": "core.default", "surface_id": "demo_chat"})
    assert response.status_code == 200, response.text
    assert memory_extraction_enabled_sync("default", TENANT, "ada", "conv-new") is False
    listed = {c["id"]: c for c in list_conversations_sync("default", TENANT, "ada")}
    assert listed["conv-new"]["memory_extraction"] is False
    assert api.call("PUT", "/conversations/conv-new/extraction", person="grace",
                    json={"enabled": False}).status_code == 404
    # Turning it on needs no row.
    assert api.call("PUT", "/conversations/conv-other/extraction", json={"enabled": True}).status_code == 200
    assert "conv-other" not in {c["id"] for c in list_conversations_sync("default", TENANT, "ada")}


def test_my_facts_include_the_organizations_project_facts(api: _Api) -> None:
    """G114: the person's panel shows the project facts the agent also uses, as their organization's."""
    mine = _add(api, "I live in Lisbon", kind="profile", subject="home city")["fact"]
    org = api.call("POST", "/facts/project", person="admin", roles="tenant-admin",
                   json={"text": "Our fiscal year starts in April", "subject": "fiscal year start"}).json()["fact"]

    facts = api.call("GET", "/facts").json()["facts"]
    assert [(f["id"], f["owner"]) for f in facts] == [(mine["id"], "you"), (org["id"], "organization")]
    assert [f["id"] for f in api.call("GET", "/facts", params={"include_project": "false"}).json()["facts"]] == [
        mine["id"]]
    # The person cannot change or forget the organization's fact.
    assert api.call("PATCH", f"/facts/{org['id']}", json={"pinned": True}).status_code == 404
    assert api.call("DELETE", f"/facts/{org['id']}").status_code == 404


def test_an_instruction_says_whether_every_chat_applies_it(api: _Api) -> None:
    """G233: the panel marks an applied instruction, and confirming an inferred one applies it."""
    from motet.core.types import MemoryScopeType

    rule = _add(api, "I want short answers with bullet points", kind="instruction")["fact"]
    other = _add(api, "I live in Lisbon", kind="profile", subject="home city")["fact"]
    guess = api.world.manager.store_memory(
        content="You probably want formal replies", type="fact", long_term=True, scope=MemoryScopeType.PRINCIPAL,
        motet_context=api.world.context("conv-x"), source="inferred", kind="instruction")["id"]

    listed = {f["id"]: f for f in api.call("GET", "/facts").json()["facts"]}
    assert listed[rule["id"]]["every_turn"] == "applied" and listed[other["id"]]["every_turn"] is None
    assert listed[guess]["every_turn"] == "unconfirmed"

    assert api.call("PATCH", f"/facts/{guess}", json={"confirm": True}).status_code == 200
    listed = {f["id"]: f for f in api.call("GET", "/facts").json()["facts"]}
    assert listed[guess]["every_turn"] == "applied" and listed[guess]["source"] == "user_confirmed"


def test_a_held_fact_is_listed_and_the_persons_confirm_makes_it_current(api: _Api) -> None:
    from motet.core.types import MemoryScopeType

    stated = _add(api, "You are vegetarian", subject="diet")["fact"]
    ctx = api.world.context("conv-x")
    held = api.world.manager.store_memory(
        content="You eat fish", type="fact", long_term=True, scope=MemoryScopeType.PRINCIPAL, motet_context=ctx,
        source="inferred", subject="diet", conflicts_with=[stated["id"]], supersede_by_subject=False)["id"]

    listed = {f["id"]: f for f in api.call("GET", "/facts").json()["facts"]}
    assert listed[held]["status"] == "held" and listed[held]["conflicts_with"] == [stated["id"]]
    confirmed = api.call("PATCH", f"/facts/{held}", json={"confirm": True}).json()
    assert confirmed["fact"]["status"] == "current" and confirmed["superseded"][0]["id"] == stated["id"]


def test_memory_unavailable_reads_as_a_product_message(api: _Api, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.interfaces.api.v1.memories import MEMORY_UNAVAILABLE

    monkeypatch.setattr("motet.interfaces.api.v1.memories._stack_for_principal",
                        lambda _principal: (Config(), SimpleNamespace(memory=None, memory_manager=None)))
    response = api.call("GET", "/facts")
    assert response.status_code == 503 and response.json()["detail"] == MEMORY_UNAVAILABLE
    assert "manager" not in MEMORY_UNAVAILABLE


# --- the memory policy ---


def test_an_admin_sets_the_memory_policy_and_reads_what_it_resolves_to(api: _Api) -> None:
    assert api.call("GET", "/policy").status_code == 403
    default = api.call("GET", "/policy", person="admin", roles="tenant-admin").json()
    assert default["effective"]["extraction"] is True  # a chat agent's, by default
    assert default["effective"]["extraction_model"]["model_name"] == "claude-haiku-5-5"

    body = {"extraction": True, "extraction_budget_usd_month": 5,
            "projects": {"default": {"agents": {"core.default": {"extraction": False}}}}}
    stored = api.call("PUT", "/policy", person="admin", roles="tenant-admin", json=body)
    assert stored.status_code == 200, stored.text
    assert [r["command_type"] for r in api.audit] == ["api.memory_policy_set"]
    off = api.call("GET", "/policy", person="admin", roles="tenant-admin",
                   params={"agent_id": "core.default"}).json()
    assert off["effective"]["extraction"] is False and off["effective"]["extraction_reason"] == "policy"
    assert off["policy"]["extraction_budget_usd_month"] == 5

    assert api.call("PUT", "/policy", person="admin", roles="tenant-admin",
                    json={"extraction_model": {"provider": "anthropic", "model_name": "no-such-model"}}).status_code == 422
    assert api.call("PUT", "/policy", person="admin", roles="tenant-admin", json={"bogus": 1}).status_code == 422
    api.audit_fails = True
    assert api.call("PUT", "/policy", person="admin", roles="tenant-admin", json={}).status_code == 503
    api.audit_fails = False
    assert api.call("GET", "/policy", person="admin", roles="tenant-admin").json()["policy"][
        "extraction_budget_usd_month"] == 5  # nothing changed


# --- an organization's view ---


def test_an_admin_sees_counts_and_metadata_but_no_text(api: _Api) -> None:
    _add(api, "I live in Boston", kind="profile", subject="home city")
    _add(api, "I live in Lisbon", kind="profile", subject="home city")
    _add(api, "I am vegan", person="grace", kind="preference")

    summary = api.call("GET", "/facts/summary", person="admin", roles="tenant-admin")
    assert summary.status_code == 200, summary.text
    people = {p["principal_id"]: p for p in summary.json()["people"]}
    assert (people["ada"]["total"], people["ada"]["superseded"], people["grace"]["total"]) == (2, 1, 1)
    assert "Boston" not in summary.text

    meta = api.call("GET", "/facts/people/ada", person="admin", roles="tenant-admin").json()
    assert meta["count"] == 2 and all("text" not in f and "subject" not in f for f in meta["facts"])
    assert "Boston" not in repr(meta)
    assert api.audit == []


@pytest.mark.parametrize("method,path", [
    ("GET", "/facts/summary"), ("GET", "/facts/people/ada"), ("POST", "/facts/people/ada/view"),
    ("POST", "/facts/people/ada/export"), ("POST", "/facts/people/ada/forget"), ("GET", "/facts/project"),
    ("POST", "/facts/project"),
])
def test_a_member_is_refused_every_admin_route(api: _Api, method: str, path: str) -> None:
    body = {"reason": "curious, really", "all": True, "text": "x"}
    assert api.call(method, path, person="grace", json=body if method == "POST" else None).status_code == 403


def test_the_view_records_the_reason_in_audit_before_it_reads(api: _Api) -> None:
    fact = _add(api, "I live in Boston")["fact"]

    viewed = api.call("POST", "/facts/people/ada/view", person="admin", roles="tenant-admin",
                      json={"reason": "Support ticket 4411: the user asked what is stored"})
    assert viewed.status_code == 200, viewed.text
    assert [f["text"] for f in viewed.json()["facts"]] == ["You live in Boston"]
    (row,) = api.audit
    assert row["command_type"] == "api.memory_view" and row["subject_id"] == "ada"
    assert row["access_basis"] == "reason" and row["item_ref"] == "memory:ada" and not row["grant_id"]
    assert row["principal_id"] == "admin" and row["tenant_id"] == TENANT and row["project_id"] == "default"
    assert row["detail"] == "Support ticket 4411: the user asked what is stored" and row["strict"] is True
    assert fact["text"] not in repr(row)

    assert api.call("POST", "/facts/people/ada/view", person="admin", roles="tenant-admin",
                    json={"reason": "no"}).status_code == 403  # a reason of 5 characters or more

    api.audit_fails = True
    refused = api.call("POST", "/facts/people/ada/view", person="admin", roles="tenant-admin",
                       json={"reason": "Support ticket 4412"})
    assert refused.status_code == 503 and "Boston" not in refused.text


def test_export_and_admin_forget_are_audited(api: _Api) -> None:
    old = _add(api, "I work as a nurse", subject="job")["fact"]
    new = _add(api, "I teach chemistry", subject="job")["fact"]
    grace = _add(api, "I am vegan", person="grace")["fact"]

    export = api.call("POST", "/facts/people/ada/export", person="admin", roles="tenant-admin",
                      json={"reason": "The user's own data request"}).json()
    assert {f["id"] for f in export["facts"]} == {old["id"], new["id"]}
    assert api.call("POST", "/facts/people/ada/forget", person="admin", roles="tenant-admin",
                    json={"reason": "Asked to be forgotten"}).status_code == 400
    assert api.call("POST", "/facts/people/ada/forget", person="admin", roles="tenant-admin",
                    json={"all": True}).status_code == 403  # a case or a reason is needed

    forgot = api.call("POST", "/facts/people/ada/forget", person="admin", roles="tenant-admin",
                      json={"fact_ids": [new["id"], grace["id"]], "reason": "Asked to be forgotten"}).json()
    assert forgot["deleted"] == 2 and forgot["cascaded"] == 1  # the nurse fact went with it; Grace's stayed
    assert [r["command_type"] for r in api.audit] == ["api.memory_export", "api.memory_forget"]
    assert {r["subject_id"] for r in api.audit} == {"ada"}
    assert [f["id"] for f in api.call("GET", "/facts", person="grace").json()["facts"]] == [grace["id"]]


def test_an_open_case_is_the_basis_and_an_organization_set_to_off_refuses(
        api: _Api, memory_records: Dict[str, Any]) -> None:
    from datetime import datetime, timedelta, timezone

    from motet.core.privacy.grants import Grant, GrantKind

    _add(api, "I live in Boston")
    now = datetime.now(timezone.utc)
    memory_records["access_grants"].create(Grant(
        grant_id="case-1", tenant_id=TENANT, kind=GrantKind.CASE_ACCESS, holder_id="admin", granted_by="admin",
        starts_at=now - timedelta(minutes=1), ends_at=now + timedelta(days=7), case_id="case-1",
        reason="Departure review", people=("ada",)))
    viewed = api.call("POST", "/facts/people/ada/view", person="admin", roles="tenant-admin", json={})
    assert viewed.status_code == 200, viewed.text  # inside the case, no reason asked
    (row,) = api.audit
    assert row["access_basis"] == "case" and row["grant_id"] == "case-1" and row["detail"] == "Departure review"
    assert api.call("POST", "/facts/people/grace/view", person="admin", roles="tenant-admin",
                    json={}).status_code == 403  # the case does not cover Grace: a reason is needed

    tenant = memory_records["tenant"].get_tenant(TENANT)
    memory_records["tenant"].update_tenant({**tenant, "admin_data_access": "off"})
    refused = api.call("POST", "/facts/people/ada/view", person="admin", roles="tenant-admin",
                       json={"reason": "Looking at the departure"})
    assert refused.status_code == 403 and "off" in refused.json()["detail"] and "Boston" not in refused.text
    assert len(api.audit) == 1  # a refused read writes no access row


def test_project_facts_are_written_by_admins_and_reach_everyone_in_the_project(api: _Api) -> None:
    written = api.call("POST", "/facts/project", person="admin", roles="tenant-admin",
                       json={"text": "Our fiscal year starts in April", "subject": "fiscal year start"})
    assert written.status_code == 200, written.text
    fact = written.json()["fact"]
    assert fact["source"] == "admin" and fact["scope"] == "global" and fact["principal_id"] is None
    assert [f["id"] for f in api.call("GET", "/facts/project", person="admin",
                                      roles="tenant-admin").json()["facts"]] == [fact["id"]]

    grace = api.world.context("conv-g", principal_id="grace")
    state = MemoryRecallProvider().apply(
        ContextPipelineState(messages=[Message(role="user", content="When does our fiscal year start?")]),
        data=SimpleNamespace(include_memory_recall=True), motet=grace, logger=structlog.get_logger("test"))
    assert fact["id"] in [i["id"] for i in state.context_info["memory_items"]]

    assert api.call("DELETE", f"/facts/project/{fact['id']}", person="admin",
                    roles="tenant-admin").json()["deleted"] == 1
    assert api.call("DELETE", f"/facts/project/{fact['id']}", person="admin",
                    roles="tenant-admin").status_code == 404
