"""
Motet - Tests: a turn holds its conversation, reads its inbox and starts what comes next

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    The turn's side of the conversation inbox against a real Valkey: a turn
    claims its conversation and a nested turn of the same task is a guest; a
    turn that finds another running ends its slice and is resumed by that
    turn's release, in order, skipping one that is gone; a replayed slice
    reads what it read the first time and nothing that arrived since; a
    stopped or failed turn leaves no message unaccounted for; a message
    that arrived too late, or a queued one, starts a turn of its own as the
    person who sent it, with their current roles, or goes back to the queue.
    The agent loop reads the inbox at the head of each iteration, after the
    tool results, and before it ends, inside its own limits; a reply without
    tools does the same. A sub-agent holds its own conversation under its
    parent's task: it reads what the person sends there, stores its reply
    with it, says so in its result, and frees the conversation.

Dependencies:
    - pytest; the Valkey the unit tests use (``MOTET_REDIS_URL``)
    - motet.core.orchestration.turn.turn_inbox
    - motet.core.commands.builtin.conversation_turn

Usage:
    pytest tests/unit/core/orchestration/test_turn_inbox.py -q
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.commands import continuation as cont
from motet.core.commands.builtin import conversation_turn
from motet.core.commands.continuation import CommandSuspended, ContinuationJournal
from motet.core.conversations import inbox as inbox_module
from motet.core.conversations.inbox import ConversationInbox, new_entry
from motet.core.orchestration.turn import turn_inbox as module
from motet.core.orchestration.turn.turn_inbox import enter_conversation, hold_reason, turn_inbox
from motet.core.types import INBOX_METADATA_KEY, Message
from tests.fixtures.inbox_turns import OWNER, TENANT, loop, reply_step, send, suspend, texts, tool_step, turn


def test_a_turn_holds_its_conversation_and_a_nested_one_is_its_guest(conversation: str) -> None:
    motet = turn(conversation, "a")
    inbox = enter_conversation(motet, agent_id="core.default")
    assert inbox.held and turn_inbox(motet) is inbox
    nested = enter_conversation(turn(conversation, "b", task="task-a", parent=motet.command_id))
    assert not nested.held
    send(conversation, "use tabs")
    assert nested.take() == []
    [message] = inbox.take()
    assert (message.role, message.content) == ("user", "use tabs")
    assert message.metadata[INBOX_METADATA_KEY]["sender"] == "person"
    assert nested.settle() is None and ConversationInbox(TENANT, conversation).marker() is not None
    assert inbox.settle() is None and ConversationInbox(TENANT, conversation).marker() is None


def test_a_turn_without_a_conversation_and_a_workflow_step_hold_nothing(conversation: str) -> None:
    assert not enter_conversation(turn("", "a")).held
    step = turn(conversation, "b", parent="workflow")
    step.metadata["current_workflow_run_id"] = "run-1"
    assert not enter_conversation(step).held
    assert turn_inbox(SimpleNamespace()).take() == []


def test_a_busy_conversation_suspends_the_turn_and_the_release_resumes_it(conversation: str, woken: List[str]) -> None:
    first = enter_conversation(turn(conversation, "a"))
    second = turn(conversation, "b", journal=ContinuationJournal(f"b-{conversation}", [], tenant_id=TENANT))
    suspend(second)
    assert woken == []
    assert first.settle() == "task-b" and woken == [second.command_id]
    assert ConversationInbox(TENANT, conversation).marker().loop_id == second.command_id
    # The resumed slice consumes its recorded wait and finds the conversation its own.
    second._continuation_journal._cursor = 0
    second._continuation_journal.lookup = lambda index, helper, command_type: {}
    assert enter_conversation(second).held


def test_a_conversation_that_comes_free_while_the_turn_suspends_resumes_it_at_once(
    conversation: str, woken: List[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = enter_conversation(turn(conversation, "a"))
    second = turn(conversation, "b", journal=ContinuationJournal(f"b-{conversation}", [], tenant_id=TENANT))
    create = cont.create_provisional_node

    def _create(*args: Any, **kwargs: Any) -> None:
        create(*args, **kwargs)
        first.settle()

    monkeypatch.setattr(cont, "create_provisional_node", _create)
    with pytest.raises(CommandSuspended):
        enter_conversation(second)
    assert cont.finalize_suspension(second.command_id, transport_json="{}", waiter_id="w", resume_epoch=0,
                                    tenant_id=TENANT) is True


def test_a_waiting_turn_that_is_gone_is_passed_over(conversation: str, woken: List[str], valkey: Any) -> None:
    first = enter_conversation(turn(conversation, "a"))
    for name in ("b", "c"):
        suspend(turn(conversation, name, journal=ContinuationJournal(f"{name}-{conversation}", [], tenant_id=TENANT)))
    valkey.delete(cont.node_key(f"b-{conversation}", TENANT))
    assert first.settle() == "task-c" and woken == [f"c-{conversation}"]


def test_without_a_slice_to_end_the_turn_polls_and_gives_up_in_time(
    conversation: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = enter_conversation(turn(conversation, "a"))
    monkeypatch.setattr("motet.core.orchestration.turn.runtime.raise_if_turn_cancelled", lambda motet: None)
    monkeypatch.setattr("motet.core.workers.concurrency_primitives.worker_sleep", lambda s: first.settle())
    assert enter_conversation(turn(conversation, "b")).held
    with pytest.raises(module.ConversationBusy):
        enter_conversation(turn(conversation, "c"), wait_seconds=0)


def test_a_replayed_slice_reads_what_it_read_and_nothing_newer(conversation: str) -> None:
    motet = turn(conversation, "a")
    inbox = enter_conversation(motet)
    send(conversation, "one")
    assert texts(inbox.take()) == ["one"]
    assert inbox.take() == []
    send(conversation, "two")
    again = enter_conversation(turn(conversation, "a", replaying=True))
    assert texts(again.take()) == ["one"]
    assert again.take() == []                    # returned nothing the first time
    again._motet.replaying = False
    assert texts(again.take()) == ["two"]


def test_a_replayed_turn_that_lost_its_conversation_goes_on_without_it(conversation: str) -> None:
    enter_conversation(turn(conversation, "b"))
    assert not enter_conversation(turn(conversation, "a", replaying=True)).held


def test_the_loops_end_returns_what_arrived_in_time_and_leaves_what_a_suspended_turn_cannot_read(
    conversation: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: List[str] = []
    monkeypatch.setattr(module, "_start_message_turn", lambda box, nxt, **_: started.append(nxt.payload["text"]) or True)
    inbox = enter_conversation(turn(conversation, "a"))
    send(conversation, "and the tests")
    assert texts(inbox.close()) == ["and the tests"]
    send(conversation, "later")
    assert inbox.close(reopen=False) == []
    assert inbox.settle(suspension_id="ckpt-1") and started == ["later"]


def test_a_failed_turns_messages_are_the_next_turns_to_store(conversation: str) -> None:
    inbox = enter_conversation(turn(conversation, "a"))
    send(conversation, "read")
    inbox.take()
    send(conversation, "unread")
    inbox.abandon(stored=False)
    following = enter_conversation(turn(conversation, "b"))
    assert texts(following.unanswered) == ["read", "unread"]
    assert all(m.metadata[INBOX_METADATA_KEY]["answered"] is False for m in following.unanswered)
    assert following.take() == []


def test_a_stopped_turns_row_has_its_messages_and_the_next_turn_does_not(conversation: str) -> None:
    inbox = enter_conversation(turn(conversation, "a"))
    send(conversation, "unread")
    assert texts(inbox.drain()) == ["unread"] and texts(inbox.taken) == ["unread"]
    inbox.abandon(stored=True)
    assert enter_conversation(turn(conversation, "b")).unanswered == []


def test_a_stop_in_a_resumed_slice_keeps_what_the_loop_had_read(conversation: str) -> None:
    first = enter_conversation(turn(conversation, "a", task="task-a"))
    send(conversation, "read one")
    first.take()
    send(conversation, "read two")
    first.take()
    send(conversation, "never read")
    resumed = enter_conversation(turn(conversation, "a", task="task-a", replaying=True))
    assert texts(resumed.drain()) == ["never read"]
    assert texts(resumed.taken) == ["read one", "read two", "never read"]
    assert [m.metadata[INBOX_METADATA_KEY].get("answered") for m in resumed.taken] == [None, None, False]


def test_a_stop_after_the_loop_replayed_its_reads_has_each_once(conversation: str) -> None:
    first = enter_conversation(turn(conversation, "a", task="task-a"))
    send(conversation, "read one")
    first.take()
    resumed = enter_conversation(turn(conversation, "a", task="task-a", replaying=True))
    assert texts(resumed.take()) == ["read one"]
    assert resumed.drain() == [] and texts(resumed.taken) == ["read one"]


@pytest.mark.parametrize("stop_reason,held", [
    ("stop", ""), (None, ""), ("max_iterations", "limit"), ("stalled", "limit"), ("error", "failed"),
    ("auth_required", "auth_required"),
])
def test_only_a_reply_lets_the_queue_go_on(stop_reason: Any, held: str) -> None:
    assert hold_reason(stop_reason) == held


# -- a message's own turn -----------------------------------------------------------------------------------------

@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The platform worker's side: what it started, and what it reads about the person."""
    from motet.core.cost.budget_enforcer import BudgetDecision, EnforcementAction

    side = SimpleNamespace(started=[], roles=["user"], spend=BudgetDecision(EnforcementAction.ALLOW), refuse=None)

    def _roles(tenant_id: str, principal_id: str) -> List[str]:
        if side.refuse:
            raise side.refuse
        return side.roles

    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")
    monkeypatch.setattr("motet.core.orchestration.scheduling.owner_roles.owner_roles", _roles)
    monkeypatch.setattr("motet.core.cost.budget_enforcer.get_budget_enforcer",
                        lambda: SimpleNamespace(check_budget=lambda *a, **k: side.spend))
    monkeypatch.setattr("motet.core.distributed.task_control.register_live_task", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.workers.command_invoker.new_global_invoker",
                        SimpleNamespace(initialize=lambda: None, start=side.started.append))
    return side


def _queue(conversation_id: str, content: Dict[str, Any]) -> None:
    entry = new_entry(OWNER, conversation_id, content, agent_id="core.default")
    ConversationInbox(TENANT, conversation_id).write(entry, loop_id="x", task_id="x", mode="queue")


def test_a_queued_message_runs_as_the_person_with_its_own_settings_and_todays_roles(
    conversation: str, platform: Any,
) -> None:
    inbox = enter_conversation(turn(conversation, "a"))
    _queue(conversation, {"text": "write the notes", "turn": {
        "overrides": {"model_name": "small"}, "stamps": {"surface_id": "web", "principal_roles": ["admin"]}}})
    task_id = inbox.settle()
    [command] = platform.started
    context, marker = command.distributed_context, ConversationInbox(TENANT, conversation).marker()
    assert (context.task_id, command.command_id) == (task_id, marker.loop_id)
    assert (context.principal_id, context.parent_command_id, context.conversation_id) == ("ada", None, conversation)
    assert context.metadata["principal_roles"] == ["user"] and context.metadata["surface_id"] == "web"
    assert command.data.overrides.model_name == "small"
    assert [m["content"] if isinstance(m, dict) else m.content for m in command.data.messages] == ["write the notes"]


@pytest.mark.parametrize("why", ["not_a_member", "over_budget"])
def test_a_person_who_may_not_run_a_turn_keeps_the_message_in_the_queue(conversation: str, platform: Any, why: str) -> None:
    from motet.core.cost.budget_enforcer import BudgetDecision, EnforcementAction
    from motet.core.orchestration.scheduling.owner_roles import NotAMember

    if why == "not_a_member":
        platform.refuse = NotAMember("ada is not a member")
    else:
        platform.spend = BudgetDecision(EnforcementAction.BLOCK, "daily", 1.0, 1.2)
    inbox = enter_conversation(turn(conversation, "a"))
    _queue(conversation, {"text": "write the notes"})
    assert inbox.settle() is None and platform.started == []
    box = ConversationInbox(TENANT, conversation)
    assert [e["text"] for e in box.queue().entries] == ["write the notes"] and box.queue().held == "refused"
    assert box.marker() is None


@pytest.mark.parametrize("assignment", [None, "acme"])
def test_only_the_platform_worker_starts_a_persons_turn_the_api_and_a_seat_ask_it(
    conversation: str, platform: Any, monkeypatch: pytest.MonkeyPatch, assignment: Any,
) -> None:
    asked: List[Any] = []
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: assignment)
    monkeypatch.setattr("motet.core.workers.platform_request.ask_platform", lambda command, *a, **k: asked.append(command) or {"started": True})
    inbox = enter_conversation(turn(conversation, "a"))
    _queue(conversation, {"text": "write the notes"})
    inbox.settle()
    assert len(asked) == 1 and platform.started == []


def test_a_seat_starts_no_turn_for_anyone_else(conversation: str, platform: Any) -> None:
    box = ConversationInbox(TENANT, conversation)
    box.claim(loop_id="a", task_id="task-a")
    _queue(conversation, {"text": "write the notes"})
    nxt = box.release("a")
    with pytest.raises(PermissionError):
        conversation_turn.start_conversation_turn(box, nxt.loop_id, nxt.task_id, principal_id="mallory")
    assert platform.started == []


def test_the_sweep_starts_a_turn_whose_predecessor_was_lost(
    conversation: str, woken: List[str], monkeypatch: pytest.MonkeyPatch, valkey: Any,
) -> None:
    enter_conversation(turn(conversation, "a"))
    suspend(turn(conversation, "b", journal=ContinuationJournal(f"b-{conversation}", [], tenant_id=TENANT)))
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_portal_redis_client", lambda *_a, **_k: valkey)
    monkeypatch.setattr("motet.core.tenancy.tenant_projection.scan_each_tenant",
                        lambda *a, **k: iter([inbox_module.waiting_index_key(TENANT)]))
    assert module.sweep_waiting_conversations() == 0
    monkeypatch.setattr(ConversationInbox, "is_stale", lambda self, marker: marker.loop_id == f"a-{conversation}")
    assert module.sweep_waiting_conversations() == 1 and woken == [f"b-{conversation}"]


# -- the agent loop reads the inbox -------------------------------------------------------------------------------

def test_a_message_sent_during_a_tool_call_is_read_after_its_result(conversation: str) -> None:
    motet = turn(conversation, "a")
    enter_conversation(motet)
    result, seen = loop(motet, [tool_step(conversation, "use tabs"), reply_step("done")], stalled_iterations=2)
    assert seen[1] == ["hello", "calling", "result", "use tabs"] and result["final_response"] == "done"
    [(event, fields)] = [e for e in motet.events if e[0] == "steer_taken"]
    [message] = fields["messages"]
    assert message["message_id"] and message["sent_at"] > 0
    assert (message["sender"], message["text"], message["attachments"]) == ("person", "use tabs", [])


def test_a_message_sent_during_the_reply_is_answered_in_the_same_turn(conversation: str) -> None:
    motet = turn(conversation, "a")
    inbox = enter_conversation(motet)
    result, seen = loop(motet, [reply_step("first", conversation, "and the tests"), reply_step("second")])
    assert seen[1] == ["hello", "first", "and the tests"] and result["final_response"] == "second"
    assert [(m.role, m.content) for m in inbox.taken] == [("assistant", "first"), ("user", "and the tests")]
    assert ConversationInbox(TENANT, conversation).marker().state == "closing"


@pytest.mark.parametrize("stop_reason,remaining", [("max_cost", 5), ("error", 5), ("suspended", 5), ("stop", 1)])
def test_a_loop_that_cannot_go_on_leaves_the_message_for_the_next_turn(
    conversation: str, stop_reason: str, remaining: int,
) -> None:
    motet = turn(conversation, "a")
    inbox = enter_conversation(motet)
    result, seen = loop(motet, [reply_step("stopped", conversation, "later", stop_reason)],
                         remaining_iterations=remaining)
    assert len(seen) == 1 and result["final_response"] == "stopped" and inbox.taken == []
    assert ConversationInbox(TENANT, conversation).release(motet.command_id).kind == "message"


def test_a_message_never_comes_between_a_call_and_its_result(conversation: str) -> None:
    motet = turn(conversation, "a")
    enter_conversation(motet)
    send(conversation, "wait")
    call = Message(role="assistant", content="", tool_calls_canonical=[
        {"call_id": "t1", "tool_name": "core.help", "arguments_json": "{}"}])
    _, seen = loop(motet, [tool_step(), reply_step("done")],
                    conversation_history=[Message(role="user", content="hello"), call])
    assert seen[0] == ["hello", ""] and seen[1][-1] == "wait"


def test_a_guests_loop_reads_nothing(conversation: str) -> None:
    owner = turn(conversation, "a")
    enter_conversation(owner)
    guest = turn(conversation, "b", task="task-a", parent=owner.command_id)
    enter_conversation(guest)
    send(conversation, "for the owner")
    _, seen = loop(guest, [tool_step(), reply_step("done")])
    assert "for the owner" not in seen[1]
    assert texts(turn_inbox(owner).take()) == ["for the owner"]


def _no_tools(motet: Any, conversation_id: str, reason: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from motet.core.orchestration.turn import no_tools

    replies = iter([("hi", "what is in my inbox?"), ("again", "")])

    def _answer(motet_: Any, *, messages: List[Any], reason: Any, **_: Any) -> Dict[str, Any]:
        text, then = next(replies)
        if then:
            send(conversation_id, then)
        return {"content": text, "usage": {"prompt_tokens": 10, "total_tokens": 10}, "cost_usd": 0.5,
                "model_calls": [{"id": text}]}

    monkeypatch.setattr(no_tools, "answer_without_tools", _answer)
    return no_tools.answer_messages_without_tools(
        motet, turn_inbox(motet), messages=[Message(role="user", content="hello")], reason=reason)


def test_after_a_greetings_reply_the_loop_answers_what_arrived(conversation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    motet = turn(conversation, "a")
    enter_conversation(motet)
    result, going_on = _no_tools(motet, conversation, "trivial", monkeypatch)
    assert result["content"] == "hi" and texts(going_on) == ["hello", "hi", "what is in my inbox?"]


def test_a_turn_asked_to_use_no_tools_answers_what_arrived_without_them(
    conversation: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    motet = turn(conversation, "a")
    enter_conversation(motet)
    result, going_on = _no_tools(motet, conversation, None, monkeypatch)
    assert going_on == [] and result["content"] == "again"
    assert (result["usage"]["prompt_tokens"], result["cost_usd"], len(result["model_calls"])) == (20, 1.0, 2)


def test_what_an_earlier_turn_never_answered_comes_before_this_turns_message(conversation: str) -> None:
    first = enter_conversation(turn(conversation, "a"))
    send(conversation, "missed")
    first.abandon(stored=False)
    inbox = enter_conversation(turn(conversation, "b"))
    history = [Message(role="system", content="s"), Message(role="user", content="now")]
    assert texts(inbox.with_unanswered(history)) == ["s", "missed", "now"]


def test_files_that_cannot_be_read_do_not_stop_the_turn(conversation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    motet = turn(conversation, "a")
    inbox = enter_conversation(motet)

    def _fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr("motet.core.orchestration.context.attachment_content.AttachmentContentProvider.apply", _fail)
    entry = new_entry(OWNER, conversation, {"text": "see this", "attachments": [{"artifact_id": "a1"}]})
    ConversationInbox(TENANT, conversation).write(entry, loop_id="x", task_id="x", mode="steer")
    [message] = inbox.take()
    assert "could not be read" in message.content_parts[1].text


@pytest.fixture
def child(conversation: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Run a sub-agent whose loop goes through the given steps; its result and the rows it stored."""
    from motet.core.orchestration.turn import subagent_turn

    rows: List[Any] = []

    def _store(motet: Any, messages: Any, reply: str, **fields: Any) -> Dict[str, Any]:
        rows.append((reply, texts(fields["joined"]), fields["conversation_id"]))
        return {"canonical_transcript_stored": True}

    monkeypatch.setattr("motet.core.conversations.transcript_storage.store_turn_transcript", _store)

    def _run(*steps: Any) -> Any:
        motet = turn(conversation, "child", task="parents-task", parent="spawn", memory=object())
        motet.metadata["surface_id"] = "chat"
        monkeypatch.setattr("motet.core.reasoning.react.agent.run_agent", lambda ctx, data: loop(ctx, list(steps))[0])
        return subagent_turn.run_subagent(motet, SimpleNamespace(reports_to=None, input="Find prices", asked=False))

    return SimpleNamespace(run=_run, rows=rows, box=ConversationInbox(TENANT, conversation))


def test_the_person_steers_a_running_sub_agent_and_its_result_says_so(conversation: str, child: Any) -> None:
    result = child.run(tool_step(conversation, "only the EU"), reply_step("EU prices"))
    assert result["final_response"] == "EU prices" and result["person_messages"] == ["only the EU"]
    assert result["reply_stored"] is True and child.rows == [("EU prices", ["only the EU"], conversation)]
    assert child.box.marker() is None  # a follow-up can start while the siblings still work


def test_a_sub_agents_conversation_takes_the_requests_chat_sends_it(conversation: str, child: Any) -> None:
    def step(data: Any) -> Any:
        marker = child.box.marker()
        assert (marker.task_id, marker.agent_id, marker.surface_id) == ("parents-task", "core.subagent", "chat")
        return reply_step("done")(data)

    assert "person_messages" not in child.run(step)


def test_a_sub_agent_without_an_answer_still_stores_what_it_was_told(conversation: str, child: Any) -> None:
    result = child.run(tool_step(conversation, "only the EU"), reply_step("limit reached", stop_reason="max_cost"))
    assert result["reply_stored"] is False and result["person_messages"] == ["only the EU"]
    assert child.rows == [("", ["only the EU"], conversation)]


def test_a_sub_agent_waiting_for_approval_frees_its_conversation(conversation: str, child: Any, valkey: Any) -> None:
    def step(data: Any) -> Any:
        return {"suspended": True, "stop_reason": "suspended", "checkpoint_id": "cp-1", "final_response": ""}

    result = child.run(tool_step(conversation, "only the EU"), step)
    assert child.box.marker() is None and child.rows == [("", ["only the EU"], conversation)]
    assert valkey.hexists(child.box._key("suspended_turns"), "cp-1") and result["person_messages"] == ["only the EU"]


def test_a_failed_sub_agent_frees_its_conversation_and_keeps_what_it_read(conversation: str, child: Any) -> None:
    def fail(data: Any) -> Any:
        raise RuntimeError("model down")

    with pytest.raises(RuntimeError):
        child.run(tool_step(conversation, "only the EU"), fail)
    assert child.box.marker() is None
    assert texts(enter_conversation(turn(conversation, "next")).unanswered) == ["only the EU"]


def test_the_fan_in_frees_a_lost_sub_agent_and_no_other_turn(conversation: str) -> None:
    from motet.core.orchestration.turn.subagent_turn import free_lost_subagent

    enter_conversation(turn(conversation, "child", task="parents-task"))
    free_lost_subagent(SimpleNamespace(tenant_id=TENANT, task_id="another"), conversation)
    assert ConversationInbox(TENANT, conversation).marker() is not None
    free_lost_subagent(SimpleNamespace(tenant_id=TENANT, task_id="parents-task"), conversation)
    assert ConversationInbox(TENANT, conversation).marker() is None


def test_a_resumed_turn_stores_what_an_earlier_one_never_answered(conversation: str) -> None:
    enter_conversation(turn(conversation, "lost"))
    send(conversation, "missed")
    ConversationInbox(TENANT, conversation).takeover(f"lost-{conversation}")
    resumed = enter_conversation(turn(conversation, "resumed"), suspension_id="cp-1")
    assert texts(resumed.with_taken([Message(role="user", content="now")])) == ["now", "missed"]
