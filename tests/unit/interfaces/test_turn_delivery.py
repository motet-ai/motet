"""
Motet - Message Delivery Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    What a chat request does in its conversation: its message starts a turn,
    joins the running one, waits in the queue, interrupts or is refused, and
    which frames the request then reads. Also how ``POST /api/v1/chat`` and
    ``WS /api/v1/chat/ws`` answer each of these.

Dependencies:
    - A Valkey on MOTET_REDIS_URL (the inbox's scripts and the task streams)
    - motet.interfaces.api.shared.turn_delivery, motet.interfaces.api.v1.chat

Usage:
    pytest tests/unit/interfaces/test_turn_delivery.py -q

Notes:
    - Stream envelopes are plain JSON here: these tests are about what is
      written and read, not the cipher.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
import json
import os
import threading
import time
import uuid
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, Iterator, List

import pytest
import redis
import redis.asyncio as aioredis
from fastapi import FastAPI
from fastapi.testclient import TestClient

import motet.core.stack as stack_module
from motet.core.agents import resolve_agent_id
from motet.core.commands.public_errors import PublicErrorException
from motet.core.conversations import inbox as inbox_module
from motet.core.conversations.inbox import ConversationInbox, Owner
from motet.core.distributed import task_stream
from motet.core.distributed.tenant_keys import task_response_stream
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from motet.core.types import Message
from motet.interfaces.api.shared import turn_delivery as td
from motet.interfaces.api.shared.auth import get_current_principal
from motet.interfaces.api.shared.errors import register_error_handlers
from motet.interfaces.api.v1 import chat as chat_api
from motet.interfaces.api.v1 import conversations as conversations_api
from tests.fixtures.sealed_command_store import KeyService

TENANT = "acme"
OWNER = Owner(TENANT, "default", "ada")


@pytest.fixture
def valkey(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    url = os.environ["MOTET_REDIS_URL"]
    client = redis.Redis.from_url(url, decode_responses=True)
    try:
        client.ping()
    except redis.exceptions.ConnectionError:
        pytest.skip("no Valkey on MOTET_REDIS_URL")
    manager = "motet.core.distributed.redis_manager"
    monkeypatch.setattr(f"{manager}.get_portal_redis_client", lambda *_a, **_k: client)
    monkeypatch.setattr(f"{manager}.get_redis_client",
                        lambda *_a, **_k: aioredis.Redis.from_url(url, decode_responses=True))
    monkeypatch.setattr("motet.core.security.encrypted_stream_codec.encode_encrypted_message_data",
                        lambda *, message_data, include_plaintext, **_k: {**include_plaintext,
                                                                          "_envelope": json.dumps(message_data)})
    monkeypatch.setattr("motet.core.security.envelope_decode_helpers.decode_command_stream_envelope",
                        lambda *, envelope_json, **_k: json.loads(envelope_json))
    sealer = SyncEncryptedPayloadStore(service_name="inbox", redis_client=client, encryption_service=KeyService())
    monkeypatch.setattr(inbox_module, "_sealer", lambda: sealer)
    yield client
    client.close()


@pytest.fixture
def box(valkey: Any) -> Iterator[ConversationInbox]:
    conversation = f"c-{uuid.uuid4().hex[:10]}"
    yield ConversationInbox(TENANT, conversation, client=valkey)
    for pattern in (f"{TENANT}:conversation:{conversation}:*", f"{TENANT}:task:{conversation}*"):
        for key in valkey.scan_iter(pattern):
            valkey.delete(key)
    valkey.srem(inbox_module.waiting_index_key(TENANT), conversation)


def _task(box: ConversationInbox, name: str = "a") -> str:
    return f"{box.conversation_id}-{name}"


def _hold(box: ConversationInbox, name: str = "a", **kwargs: Any) -> None:
    assert box.claim(loop_id=f"loop-{name}", task_id=_task(box, name), **kwargs).outcome == "held"


def _send(box: ConversationInbox, text: str = "also check the tests", context: Dict[str, Any] | None = None,
          **kwargs: Any) -> td.Delivery:
    context = {"conversation_id": box.conversation_id, "agent_id": "core.default", **(context or {})}
    return td.deliver(OWNER, box.conversation_id, [Message(role="user", content=text)], context, **kwargs)


def _write(box: ConversationInbox, event: str, name: str = "a", **payload: Any) -> None:
    task_stream.write_stream_event(event, payload, tenant_id=TENANT, project_id="default", task_id=_task(box, name),
                                   command_id=f"loop-{name}", agent_id="core.default")


def _refused(call: Any) -> Dict[str, Any]:
    with pytest.raises(PublicErrorException) as found:
        call()
    assert found.value.error.http_status == 409
    return found.value.error.http_body()


async def _names(delivery: td.Delivery) -> List[Any]:
    return [(name, body) async for name, body, _entry_id in td.joined_turn_frames(delivery)]


def test_a_message_starts_a_turn_with_the_ids_the_marker_names(box: ConversationInbox) -> None:
    sent = _send(box, task_id=_task(box))
    marker = box.marker()
    assert sent.outcome == "started" and marker is not None
    assert (sent.loop_id, sent.task_id) == (marker.loop_id, marker.task_id) == (marker.loop_id, _task(box))


def test_a_message_joins_the_running_turn_and_its_clients_are_told(box: ConversationInbox, valkey: Any) -> None:
    _hold(box)
    _write(box, "token", data="before")
    sent = _send(box, context={"mode": "auto", "max_tools": 3, "model_overrides": {"model_name": "claude-haiku-5-5"}})
    assert (sent.outcome, sent.task_id) == ("joined", _task(box))
    assert "max_tools" in sent.not_applied and "mode" not in sent.not_applied
    entries = valkey.xrange(task_response_stream(TENANT, _task(box)))
    assert [fields["event"] for _id, fields in entries] == ["token", "steered"]
    assert sent.after_entry == entries[0][0]
    told = json.loads(entries[1][1]["_envelope"])
    assert (told["message_id"], told["text"], told["sender"]) == (sent.message_id, "also check the tests", "person")


@pytest.mark.parametrize("context", [
    {"handback_tools": [{"name": "open_file"}]},
    {"handback_tool_names": ["open_file"]},
    {"prefilled_tool_calls": [{"tool_name": "core.web_fetch", "arguments": {}}]},
    {"continue_after_budget": True},
])
def test_a_request_for_another_kind_of_turn_is_refused(box: ConversationInbox, context: Dict[str, Any]) -> None:
    _hold(box)
    body = _refused(lambda: _send(box, context=context))
    assert (body["code"], body["task_id"]) == ("turn_running", _task(box))
    assert box.take("loop-a", 1) is None


def test_refuse_and_a_named_other_agent_are_refused(box: ConversationInbox) -> None:
    _hold(box, agent_id="core.default")
    assert _refused(lambda: _send(box, if_running="refuse"))["code"] == "turn_running"
    other = {"agent_id": "acme.finance"}
    assert _refused(lambda: _send(box, context=other, asked_agent=True))["code"] == "turn_running"
    assert _send(box, context=other).outcome == "joined"


def test_a_queued_message_gets_its_place_and_the_eleventh_is_refused(box: ConversationInbox) -> None:
    _hold(box)
    assert [_send(box, if_running="queue").place for _ in range(10)] == list(range(1, 11))
    assert _refused(lambda: _send(box, if_running="queue"))["code"] == "queue_full"
    assert box.take("loop-a", 1) is None


def test_queue_with_nothing_running_starts_a_turn(box: ConversationInbox) -> None:
    assert _send(box, if_running="queue").outcome == "started"


def test_interrupt_stops_the_turn_and_runs_the_message_next(
    box: ConversationInbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold(box)
    stopped: List[str] = []

    def cancel(task_id: str, **_kwargs: Any) -> None:
        stopped.append(task_id)
        box.close("loop-a", 1, mode="drain")

    monkeypatch.setattr("motet.core.distributed.task_control.get_live_task", lambda *_a, **_k: None)
    monkeypatch.setattr("motet.core.distributed.task_control.request_task_cancel", cancel)
    sent = _send(box, context={"max_tools": 3}, if_running="interrupt")
    assert stopped == [_task(box)]
    assert (sent.outcome, sent.task_id, sent.not_applied) == ("joined", "", [])
    started = box.release("loop-a", held="stopped")
    assert started.kind == "message" and box.turn_of(sent.message_id) == started.task_id


@pytest.mark.asyncio
async def test_a_joined_request_reads_from_its_message_to_the_end(box: ConversationInbox) -> None:
    _hold(box)
    _write(box, "token", data="before")
    sent = await asyncio.to_thread(_send, box)
    _write(box, "steered", message_id="msg_other", text="another tab")
    _write(box, "steer_taken", messages=[{"message_id": sent.message_id}])
    _write(box, "token", data="after")
    _write(box, "end", content="done", stop_reason="stop")
    frames = await _names(sent)
    assert [name for name, _body in frames] == ["steered", "steered", "steer_taken", "token", "end"]
    assert frames[0][1]["message_id"] == sent.message_id and frames[1][1]["message_id"] == "msg_other"
    assert frames[3][1]["t"] == "after" and frames[4][1]["content"] == "done"


@pytest.mark.asyncio
async def test_a_message_the_turn_never_read_is_followed_into_the_next_turn(box: ConversationInbox) -> None:
    _hold(box)
    box.close("loop-a", 1, mode="leave")
    sent = await asyncio.to_thread(_send, box)
    assert (sent.outcome, sent.task_id) == ("joined", "")
    following = asyncio.create_task(_names(sent))
    await asyncio.sleep(0.2)
    started = await asyncio.to_thread(box.release, "loop-a")
    task_stream.write_stream_event("end", {"content": "second"}, tenant_id=TENANT, project_id="default",
                                   task_id=started.task_id, command_id=started.loop_id)
    frames = await asyncio.wait_for(following, 10)
    assert [name for name, _body in frames] == ["steered", "end"]
    assert frames[0][1]["task_id"] == started.task_id and frames[1][1]["content"] == "second"


def test_a_turn_that_never_started_frees_its_conversation(box: ConversationInbox) -> None:
    sent = _send(box)
    td.free_unstarted(sent)
    assert box.marker() is None


def test_a_turn_a_worker_took_is_left_alone(box: ConversationInbox) -> None:
    sent = _send(box)
    box.claim(loop_id=sent.loop_id, task_id=sent.task_id)
    td.free_unstarted(sent)
    assert box.marker() is not None


# -- queued messages -------------------------------------------------------------------------------------------------


def _queued(box: ConversationInbox, text: str = "then write the note", **kwargs: Any) -> str:
    sent = _send(box, text, if_running="queue", **kwargs)
    assert sent.outcome == "queued"
    return sent.message_id


def test_an_edited_message_keeps_its_place_and_settings(box: ConversationInbox) -> None:
    _hold(box)
    first, second = _queued(box, "one", context={"max_tools": 3}), _queued(box, "two")
    td.edit_queued(OWNER, box.conversation_id, first, "one, in German")
    entries = box.queue().entries
    assert [(e["message_id"], e["text"]) for e in entries] == [(first, "one, in German"), (second, "two")]
    assert entries[0]["turn"]["context"]["max_tools"] == 3
    td.delete_queued(OWNER, box.conversation_id, first)
    assert [e["message_id"] for e in box.queue().entries] == [second]
    for act in (lambda: td.edit_queued(OWNER, box.conversation_id, first, "x"),
                lambda: td.delete_queued(OWNER, box.conversation_id, first),
                lambda: td.send_queued(OWNER, box.conversation_id, first)):
        assert _refused(act)["code"] == "not_queued"


def test_another_person_cannot_touch_a_queued_message(box: ConversationInbox) -> None:
    _hold(box)
    message = _queued(box)
    other = Owner(TENANT, "default", "bob")
    assert _refused(lambda: td.delete_queued(other, box.conversation_id, message))["code"] == "not_queued"
    assert len(box.queue().entries) == 1


def test_a_queued_message_sent_now_joins_the_running_turn(box: ConversationInbox) -> None:
    _hold(box)
    message = _queued(box)
    sent = td.send_queued(OWNER, box.conversation_id, message)
    assert (sent.outcome, sent.task_id) == ("joined", _task(box)) and box.queue().entries == []
    read = box.take("loop-a", 1)
    assert read is not None and [e["message_id"] for e in read.entries] == [message]


@pytest.mark.parametrize("allowed", [True, False])
def test_a_held_message_sent_now_starts_its_turn_or_goes_back(
    box: ConversationInbox, monkeypatch: pytest.MonkeyPatch, allowed: bool
) -> None:
    from motet.core.commands.builtin import conversation_turn

    _hold(box)
    first, second = _queued(box, "one"), _queued(box, "two")
    box.close("loop-a", 1, mode="drain")
    box.release("loop-a", held="stopped")
    assert box.queue().held == "stopped"
    started: List[Any] = []

    def turn(tenant_id: str, conversation_id: str, loop_id: str, task_id: str, message: Dict[str, Any]) -> Any:
        if not allowed:
            raise conversation_turn.TurnRefused("over the limit")
        started.append((loop_id, task_id, message["message_id"], message["text"]))
        context = SimpleNamespace(tenant_id=TENANT, project_id="default", principal_id="ada",
                                  conversation_id=conversation_id, task_id=task_id)
        return SimpleNamespace(distributed_context=context, command_id=loop_id, get_command_type=lambda: "core.agent_turn")

    monkeypatch.setattr(conversation_turn, "_message_turn", turn)
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "platform")
    monkeypatch.setattr("motet.core.distributed.task_control.register_live_task", lambda *_a, **_k: None)
    monkeypatch.setattr("motet.core.workers.command_invoker.new_global_invoker",
                        SimpleNamespace(initialize=lambda: None, start=lambda command: None))
    sent = td.send_queued(OWNER, box.conversation_id, first)
    waiting = [e["message_id"] for e in box.queue().entries]
    if allowed:
        assert (sent.outcome, waiting, box.queue().held) == ("started", [second], "")
        assert started == [(sent.loop_id, sent.task_id, first, "one")]

        async def opening() -> Any:
            from motet.interfaces.api.shared.task_stream_sse import task_frames

            async with aclosing(task_frames(sent.task_id, TENANT, start_id="0")) as frames:
                async for frame in frames:
                    return frame

        frame = asyncio.run(asyncio.wait_for(opening(), 10))
        assert frame[0] == "steer_taken"
        assert [(m["message_id"], m["text"]) for m in frame[1]["messages"]] == [(first, "one")]
    else:
        assert (sent.outcome, sent.task_id, waiting, box.queue().held) == ("queued", "", [first, second], "refused")
        assert box.marker() is None


def test_the_queue_routes(box: ConversationInbox, api: SimpleNamespace) -> None:
    _hold(box)
    first, second = _queued(box, "one"), _queued(box, "two")
    base = f"/api/v1/conversations/{box.conversation_id}/queue"
    edited = api.client.put(f"{base}/{first}", json={"text": "uno"})
    assert edited.status_code == 200, edited.text
    assert [(m["text"], m["place"]) for m in edited.json()["messages"]] == [("uno", 1), ("two", 2)]
    assert [m["message_id"] for m in api.client.delete(f"{base}/{second}").json()["messages"]] == [first]
    assert api.client.post(f"{base}/{first}/send").json() == {
        "message_id": first, "outcome": "joined", "task_id": _task(box)}
    gone = api.client.delete(f"{base}/{first}")
    assert (gone.status_code, gone.json()["code"]) == (409, "not_queued")


# -- the routes ------------------------------------------------------------------------------------------------------


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch, valkey: Any) -> SimpleNamespace:
    state = SimpleNamespace(contexts=[], tasks=[], gate=None)
    principal = SimpleNamespace(id="ada", tenant_id=TENANT, project_id="default", roles=["member"], claims={})

    class _Stack:
        def __init__(self, cfg: Any) -> None:
            self.config = cfg
            self.orchestrator = self

        async def stream_events(self, stack: Any, msgs: Any, context: Any = None) -> AsyncIterator[dict]:
            state.contexts.append(dict(context or {}))
            state.tasks.append(getattr(self, "_current_trace_id", None))
            yield {"event": "task_created", "task_id": state.tasks[-1]}
            yield {"event": "token", "data": "Hi", "_entry_id": "1-0"}
            while state.gate is not None and not state.gate.is_set():
                await asyncio.sleep(0.02)
            yield {"event": "end", "content": "Hi", "stop_reason": "stop", "_entry_id": "2-0"}

    async def _principal(*_args: Any) -> Any:
        return principal

    monkeypatch.setattr(stack_module, "MotetStack", _Stack)
    monkeypatch.setattr(chat_api, "principal_for_connection", _principal)
    monkeypatch.setattr(chat_api, "attach_principal_to_stack", lambda stack, principal: None)
    monkeypatch.setattr(chat_api, "apply_principal_to_config", lambda cfg, principal: None)
    monkeypatch.setattr(chat_api, "_chat_agent", lambda raw_id, tenant_id: (
        resolve_agent_id(raw_id), SimpleNamespace(allowed_surface_ids=None), True))
    monkeypatch.setattr(chat_api, "require_not_owned_by_other_sync", lambda **kw: None)
    monkeypatch.setattr(conversations_api, "require_not_owned_by_other_sync", lambda **kw: None)
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(chat_api.router)
    app.include_router(conversations_api.router)
    app.dependency_overrides[get_current_principal] = lambda: principal
    state.client = TestClient(app)
    return state


def _body(box: ConversationInbox, **more: Any) -> Dict[str, Any]:
    return {"messages": [{"role": "user", "content": "also check the tests"}],
            "conversation_id": box.conversation_id, **more}


def test_the_route_answers_each_way_a_message_meets_a_turn(api: SimpleNamespace, box: ConversationInbox) -> None:
    _hold(box)
    queued = api.client.post("/api/v1/chat", json=_body(box, if_running="queue"))
    assert queued.status_code == 202, queued.text
    assert (queued.json()["place"], queued.json()["running_task_id"]) == (1, _task(box))
    refused = api.client.post("/api/v1/chat", json=_body(box, if_running="refuse"))
    assert (refused.status_code, refused.json()["code"], refused.json()["task_id"]) == (
        409, "turn_running", _task(box))
    assert api.contexts == []


def test_a_request_that_does_not_stream_waits_for_the_joined_turns_reply(
    api: SimpleNamespace, box: ConversationInbox
) -> None:
    _hold(box)

    def finish() -> None:
        while box.take("loop-a", 1) is None:
            time.sleep(0.02)
        _write(box, "end", content="done", stop_reason="stop")

    agent = threading.Thread(target=finish)
    agent.start()
    answered = api.client.post("/api/v1/chat", json=_body(box, stream=False))
    agent.join(10)
    assert answered.status_code == 200, answered.text
    assert answered.json()["content"] == "done"
    assert answered.json()["joined_turn"]["task_id"] == _task(box)


def test_a_started_turn_runs_as_the_loop_its_marker_names(api: SimpleNamespace, box: ConversationInbox) -> None:
    answered = api.client.post("/api/v1/chat", json=_body(box, stream=True))
    marker = box.marker()
    assert answered.status_code == 200 and marker is not None
    assert (api.contexts[0]["turn_loop_id"], api.tasks) == (marker.loop_id, [marker.task_id])


def test_a_caller_cannot_choose_the_loop(api: SimpleNamespace, box: ConversationInbox) -> None:
    api.client.post("/api/v1/chat", json=_body(box, stream=True, context={"turn_loop_id": "mine"}))
    assert api.contexts and api.contexts[0]["turn_loop_id"] != "mine"


def test_a_socket_takes_a_message_while_its_turn_runs(api: SimpleNamespace, box: ConversationInbox) -> None:
    api.gate = threading.Event()
    with api.client.websocket_connect("/api/v1/chat/ws") as ws:
        ws.send_json(_body(box))
        assert [ws.receive_json()["event"] for _ in range(2)] == ["task_created", "token"]
        ws.send_json(_body(box, if_running="queue"))
        queued = ws.receive_json()
        ws.send_json(_body(box, if_running="refuse"))
        refused = ws.receive_json()
        api.gate.set()
        ended = ws.receive_json()
    assert (queued["event"], queued["data"]["place"]) == ("queued", 1)
    assert (refused["event"], refused["data"]["code"]) == ("error", "turn_running")
    assert (ended["event"], ended["data"]["content"]) == ("end", "Hi")
