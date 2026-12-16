"""
Motet - The process tools' offer to keep a workspace running

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-23

Description:
    ``offer_keep_running`` on ``core.code_process`` and
    ``core.skill_process`` shows the person a card and never keeps the
    workspace running itself. Covered: with a program running, the answer
    carries the card's fields (the question, the workspace in the person's
    words, the programs, each choice held to the organization's cap, the
    cost line) and tells the model the person now sees it; with the
    organization's setting off, the workspace kept running already,
    nothing running, or the person's own workspace attached, the answer is
    words with no card; the loop finds the card in any envelope a call's
    result comes in, and the chat's frame carries its fields.

Dependencies:
    - motet.core.tools.builtin.keep_running_offer: the module under test
    - motet.core.tools.builtin.workspace_processes: the action's route (context patched)
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore, for the keep-awake mark
    - motet.interfaces.api.shared.client_frames: the frame a chat client receives

Usage:
    pytest tests/unit/tools/builtin/test_keep_running_offer.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest

from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.distributed.seats.tenant import workspace_names
from motet.core.execution.image_stacks import CODE_STACK
from motet.core.execution.workspace_exec import SKILL, Workspace
from motet.core.tenancy.tenant_domains import TenantDomainRecord
from motet.core.tools.builtin import keep_running_offer, workspace_processes


def _ctx() -> Any:
    return SimpleNamespace(tenant_id="acme", conversation_id="conv-1", command_id="cmd-7", metadata={})


@pytest.fixture()
def registry() -> Iterator[SeatRegistry]:
    reg = SeatRegistry(MemorySeatStore())
    set_seat_registry(reg)
    yield reg
    set_seat_registry(None)


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, registry: SeatRegistry) -> SimpleNamespace:
    """acme's domain record (``domain``), and the programs the workspace's ``list`` answers (``running``)."""
    state = SimpleNamespace(domain=TenantDomainRecord(tenant_id="acme", status="ready", keep_awake_cap_hours=2),
                            running=["train"], lists=[])

    def _run(workspace: Workspace, header: Dict[str, Any], files: Any = ()) -> Dict[str, Any]:
        state.lists.append(header)
        return {"type": "result", "processes": [{"name": n, "state": "running"} for n in state.running]
                + [{"name": "old", "state": "exited"}]}

    monkeypatch.setattr("motet.core.execution.workspace_exec.run_process", _run)
    monkeypatch.setattr("motet.core.tenancy.tenant_domains.get_tenant_domain", lambda _tid: state.domain)
    monkeypatch.setattr(workspace_processes, "get_motet_context_optional", _ctx)
    return state


def _offer() -> Dict[str, Any]:
    out = workspace_processes.run_process_tool(workspace_processes.CODE, {"action": "offer_keep_running"})
    assert out["status"] == "success", out
    return out["result"]


def test_with_a_program_running_the_person_gets_the_card_held_to_the_cap(world) -> None:
    result = _offer()
    assert result["offered"] is True and world.lists == [{"action": "list", "name": None}]
    card = result["keep_awake_offer"]
    assert card["message"] == "This job pauses when you're away. Keep this workspace running?"
    assert (card["conversation_id"], card["bundle_id"], card["skill_name"]) == ("conv-1", "", "")
    assert card["workspace"] == "The agent's own code" and card["running"] == ["train"]
    assert card["cap_seconds"] == 2 * 3600
    assert card["choices"] == {"1h": 3600, "4h": 7200, "8h": 7200, "until_finished": 7200}
    assert "seats" in card["cost_note"]
    assert not any("bundle" in str(card[k]).lower() for k in ("message", "workspace", "cost_note"))
    assert "card" in result["text"] and "you cannot" in result["text"]


def test_with_the_organizations_setting_off_the_answer_is_words_and_no_card(world) -> None:
    from dataclasses import replace

    world.domain = replace(world.domain, keep_awake_enabled=False)
    result = _offer()
    assert result["offered"] is False and "keep_awake_offer" not in result
    assert "does not let workspaces be kept running" in result["text"] and "core__schedule_command" in result["text"]
    assert world.lists == []  # nothing asked of the workspace


def test_a_workspace_kept_running_already_or_with_nothing_running_gets_no_card(world, registry) -> None:
    import time

    seat_id = workspace_names(tenant_id="acme", conversation_id="conv-1", bundle_id="", skill_name="")["seat_id"]
    registry.keep_awake(seat_id, time.time() + 3600)
    result = _offer()
    assert result["offered"] is False and "already kept running" in result["text"]
    registry.end_keep_awake(seat_id)
    world.running = []
    result = _offer()
    assert result["offered"] is False and "No program runs" in result["text"]


def test_a_skill_workspace_is_named_by_its_skill_and_the_persons_own_workspace_gets_words(world) -> None:
    skill = Workspace(kind=SKILL, tenant_id="acme", conversation_id="conv-1", image_stack="python",
                      bundle_id="acme.docs", skill_name="pdf")
    card = keep_running_offer.offer(skill)["keep_awake_offer"]
    assert (card["workspace"], card["bundle_id"], card["skill_name"]) == ("Skill pdf", "acme.docs", "pdf")
    own = Workspace(kind="conversation", tenant_id="acme", conversation_id="conv-1", image_stack=CODE_STACK,
                    workspace_id="ws_1")
    result = keep_running_offer.offer(own)
    assert result["offered"] is False and "own workspace" in result["text"]


def test_the_loop_finds_the_card_in_any_envelope_and_nowhere_else() -> None:
    card = {"conversation_id": "c1"}
    assert keep_running_offer.find_offer({"keep_awake_offer": card}) == card
    assert keep_running_offer.find_offer({"status": "success", "result": {"keep_awake_offer": card}}) == card
    assert keep_running_offer.find_offer({"data": {"result": {"keep_awake_offer": card}}}) == card
    assert keep_running_offer.find_offer({"result": {"offered": False, "text": "no"}}) is None
    assert keep_running_offer.find_offer("text") is None


def test_the_chat_frame_carries_the_cards_fields() -> None:
    from motet.core.orchestration.stream_entries import entry_event
    from motet.interfaces.api.shared.client_frames import client_frame

    fields: List[Any] = []
    payload = {"tool_name": "core.code_process", "tool_call_id": "call_1", "conversation_id": "c1", "bundle_id": "",
               "skill_name": "", "workspace": "The agent's own code", "running": ["train"], "cap_seconds": 28800,
               "choices": {"1h": 3600}, "message": keep_running_offer.QUESTION,
               "cost_note": keep_running_offer.COST_NOTE}
    event = entry_event("keep_awake_offer", payload, fields, task_id="task-1")
    name, body = client_frame(event, "task-1")  # type: ignore[misc]
    assert name == "keep_awake_offer"
    assert body["conversation_id"] == "c1" and body["choices"] == {"1h": 3600} and "tenant_id" not in body
