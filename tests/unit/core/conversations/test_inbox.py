"""
Motet - Conversation inbox tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    One loop at a time in a conversation, against a real Valkey: a message
    sent while a turn runs is read by it or starts the next turn, never both
    and never neither. Racing requests start one turn; a message between the
    loop's end and the stored row starts one new turn; a repeated read
    returns the same messages; a turn that waits starts in order; queued
    messages run one at a time, are held after a turn without a reply, and
    can be edited, deleted and sent; a marker whose task is gone is freed
    without losing what its loop took; content is sealed at rest.

Dependencies:
    - pytest; the Valkey the unit tests use (``MOTET_REDIS_URL``)
    - motet.core.conversations.inbox

Usage:
    pytest tests/unit/core/conversations/test_inbox.py -q

Notes:
    - Each test uses a conversation of its own and deletes its keys.
"""

from __future__ import annotations

import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest
import redis

from motet.core.conversations import inbox as module
from motet.core.conversations.inbox import ConversationInbox, Owner, new_entry
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from tests.fixtures.sealed_command_store import KeyService

TENANT = "acme"
OWNER = Owner(TENANT, "default", "ada")


@pytest.fixture
def valkey() -> Iterator[Any]:
    client = redis.Redis.from_url(os.environ["MOTET_REDIS_URL"], decode_responses=True)
    try:
        client.ping()
    except redis.exceptions.ConnectionError:
        pytest.skip("no Valkey on MOTET_REDIS_URL")
    yield client
    client.close()


@pytest.fixture
def box(valkey: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[ConversationInbox]:
    sealer = SyncEncryptedPayloadStore(service_name="inbox", redis_client=valkey, encryption_service=KeyService())
    monkeypatch.setattr(module, "_sealer", lambda: sealer)
    conversation = f"c-{uuid.uuid4().hex[:10]}"
    yield ConversationInbox(TENANT, conversation, client=valkey)
    for key in valkey.scan_iter(f"{TENANT}:conversation:{conversation}:*"):
        valkey.delete(key)
    valkey.srem(module.waiting_index_key(TENANT), conversation)


def _entry(box: ConversationInbox, text: str, **kwargs: Any) -> Any:
    return new_entry(OWNER, box.conversation_id, {"text": text}, **kwargs)


def _send(box: ConversationInbox, text: str, *, loop: str = "", mode: str = "steer", **kwargs: Any) -> Any:
    loop = loop or uuid.uuid4().hex
    return box.write(_entry(box, text), loop_id=loop, task_id=f"task-{loop}", mode=mode, **kwargs)


def _texts(found: Any) -> List[str]:
    """The texts of a read (None: nothing was read) or of a list of messages."""
    entries = found.entries if isinstance(found, module.Read) else found
    return [e["text"] for e in entries or []]


def _hold(box: ConversationInbox, loop: str = "a", **kwargs: Any) -> Any:
    return box.claim(loop_id=loop, task_id=f"task-{loop}", **kwargs)


def test_a_message_starts_a_turn_in_a_free_conversation_and_steers_a_running_one(box: ConversationInbox) -> None:
    first = _send(box, "hello", loop="a")
    assert (first.outcome, first.loop_id, first.task_id) == ("started", "a", "task-a")
    assert box.marker().confirmed is False
    assert _hold(box).outcome == "held" and box.marker().confirmed is True
    second = _send(box, "use tabs", loop="b")
    assert (second.outcome, second.loop_id, second.task_id) == ("steered", "a", "task-a")
    assert _texts(box.take("a", 1)) == ["use tabs"]


def test_racing_messages_start_one_turn(box: ConversationInbox) -> None:
    with ThreadPoolExecutor(12) as pool:
        wrote = list(pool.map(lambda i: _send(box, f"m{i}", loop=f"l{i}"), range(24)))
    started = [w for w in wrote if w.outcome == "started"]
    assert len(started) == 1 and {w.task_id for w in wrote} == {started[0].task_id}
    assert len(_texts(box.take(started[0].loop_id, 1))) == 23


def test_a_repeated_read_returns_the_same_messages(box: ConversationInbox) -> None:
    _hold(box)
    _send(box, "one")
    assert _texts(box.take("a", 1)) == ["one"]
    _send(box, "two")
    assert _texts(box.take("a", 1)) == ["one"]       # the slice that made this read runs again
    assert _texts(box.take("a", 2)) == ["two"]
    assert box.take("a", 3) is None


def test_only_the_holder_reads_the_inbox(box: ConversationInbox) -> None:
    _hold(box)
    _send(box, "for a")
    assert box.take("b", 1) is None
    assert _texts(box.take("a", 1)) == ["for a"]


def test_a_message_before_the_close_reopens_the_loop(box: ConversationInbox) -> None:
    _hold(box)
    _send(box, "also check the tests")
    outcome, entries = box.close("a", 1)
    assert outcome == "reopened" and _texts(entries) == ["also check the tests"]
    assert box.close("a", 1)[0] == "reopened"        # replayed
    assert box.close("a", 2) == ("closing", None)
    _send(box, "too late")
    assert box.close("a", 2) == ("closing", None)    # a replayed close does not take what arrived since
    assert box.marker().state == "closing"


def test_messages_after_the_close_start_one_new_turn(box: ConversationInbox) -> None:
    _hold(box)
    box.close("a", 1)
    late, later = _entry(box, "late"), _entry(box, "later")
    assert box.write(late, loop_id="x", task_id="task-x").outcome == "closing"
    assert box.write(later, loop_id="y", task_id="task-y").outcome == "closing"
    assert box.turn_of(late.message_id) is None
    following = box.release("a")
    assert following.kind == "message" and following.payload["text"] == "late"
    assert box.turn_of(late.message_id) == box.turn_of(later.message_id) == following.task_id
    assert box.marker().loop_id == following.loop_id
    assert _texts(box.take(following.loop_id, 1)) == ["later"]
    box.close(following.loop_id, 2)
    assert box.release(following.loop_id).kind == "free" and box.marker() is None


def test_a_turn_of_the_same_task_is_a_guest(box: ConversationInbox) -> None:
    _hold(box)
    assert box.claim(loop_id="b", task_id="task-a", wait={"kind": "command"}).outcome == "guest"
    assert box.release("b").kind == "lost" and box.marker().loop_id == "a"


def test_waiting_turns_start_in_order(box: ConversationInbox) -> None:
    _hold(box)
    for loop in ("b", "c"):
        assert _hold(box, loop, wait={"command_id": loop}).outcome == "waiting"
    assert _hold(box, "b", wait={"command_id": "b"}).outcome == "waiting"      # a replay keeps its place
    assert _hold(box, "d").outcome == "busy"
    following = box.release("a")
    assert (following.kind, following.loop_id, following.task_id) == ("turn", "b", "task-b")
    assert following.payload["command_id"] == "b"
    assert _hold(box, "b", wait={"command_id": "b"}).outcome == "held"
    assert box.release("b").loop_id == "c"
    assert box.release("c").kind == "free"


def test_a_message_that_arrived_while_closing_goes_before_waiting_turns(box: ConversationInbox) -> None:
    _hold(box)
    _hold(box, "sched", wait={"command_id": "sched"})
    box.close("a", 1)
    _send(box, "wait, one more thing")
    following = box.release("a")
    assert following.kind == "message"
    assert box.release(following.loop_id).loop_id == "sched"


def test_refuse_and_another_agent_or_surface_find_it_busy(box: ConversationInbox) -> None:
    _hold(box, agent_id="core.default", surface_id="chat")
    assert _send(box, "x", mode="refuse").outcome == "busy"
    assert _send(box, "x", agent_id="sales.closer").outcome == "busy"
    assert _send(box, "x", agent_id="core.default", surface_id="slack").outcome == "busy"
    assert _send(box, "x", agent_id="core.default", surface_id="chat").outcome == "steered"


def test_queued_messages_run_one_at_a_time_in_order(box: ConversationInbox) -> None:
    _hold(box)
    first, second = _send(box, "first", mode="queue"), _send(box, "second", mode="queue")
    assert [(w.outcome, w.place) for w in (first, second)] == [("queued", 1), ("queued", 2)]
    assert box.take("a", 1) is None                  # the running turn never reads them
    box.close("a", 1)
    following = box.release("a")
    assert following.kind == "message" and following.payload["text"] == "first"
    assert _texts(box.queue().entries) == ["second"]
    assert box.release(following.loop_id).payload["text"] == "second"


def test_messages_queued_in_one_millisecond_run_in_the_order_they_came(
        box: ConversationInbox, monkeypatch: pytest.MonkeyPatch) -> None:
    now = int(time.time())
    clock = iter(now + 0.000005 * step for step in range(1, 100))  # all inside half a millisecond
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: next(clock)))
    _hold(box)
    sent = [str(i) for i in range(10)]
    for text in sent:
        assert _send(box, text, mode="queue").outcome == "queued"
    assert _texts(box.queue().entries) == sent


def test_a_queued_message_starts_a_turn_when_nothing_runs(box: ConversationInbox) -> None:
    assert _send(box, "now", mode="queue").outcome == "started"


def test_the_queue_takes_ten(box: ConversationInbox) -> None:
    _hold(box)
    wrote = [_send(box, str(i), mode="queue") for i in range(11)]
    assert [w.outcome for w in wrote] == ["queued"] * 10 + ["queue_full"]
    assert len(box.queue().entries) == 10


@pytest.mark.parametrize("reason", ["stopped", "failed", "limit"])
def test_a_turn_without_a_reply_holds_the_queue_but_not_waiting_turns(box: ConversationInbox, reason: str) -> None:
    _hold(box)
    _send(box, "then deploy", mode="queue")
    _hold(box, "sched", wait={"command_id": "sched"})
    assert box.release("a", held=reason).loop_id == "sched"
    assert box.queue().held == reason
    assert box.release("sched").kind == "free"       # still held
    entry = box.queue().entries[0]
    sent = box.write(_entry(box, "then deploy", message_id=entry["message_id"]), loop_id="n", task_id="task-n",
                     from_queue=True)
    assert sent.outcome == "started" and box.queue().entries == [] and box.queue().held == ""


def test_queued_messages_wait_for_a_turn_that_waits_for_approval(box: ConversationInbox) -> None:
    _hold(box)
    _send(box, "after that", mode="queue")
    assert box.release("a", suspension_id="cp1", suspended_until=time.time() + 60).kind == "free"
    assert _send(box, "and then", mode="queue").place == 2       # nothing runs, but the turn has not ended
    assert _hold(box, "resume", suspension_id="cp1").outcome == "held"
    assert box.release("resume").payload["text"] == "after that"


def test_an_expired_approval_holds_the_queue(box: ConversationInbox) -> None:
    _hold(box)
    _send(box, "after that", mode="queue")
    box.release("a", suspension_id="cp1", suspended_until=time.time() - 1)
    assert box.queue().held == "approval_expired" and len(box.queue().entries) == 1


def test_a_queued_message_is_edited_and_deleted_until_it_starts(box: ConversationInbox) -> None:
    _hold(box)
    entry = _entry(box, "draft")
    box.write(entry, loop_id="x", task_id="x", mode="queue")
    assert box.edit(_entry(box, "final", message_id=entry.message_id)) is True
    assert _texts(box.queue().entries) == ["final"]
    assert box.remove(entry.message_id) is True and box.queue().entries == []
    assert box.remove(entry.message_id) is False
    assert box.edit(entry) is False
    assert box.write(entry, loop_id="x", task_id="x", from_queue=True).outcome == "gone"


def test_a_lost_turn_keeps_what_it_took_for_the_next_one(box: ConversationInbox) -> None:
    _hold(box)
    _send(box, "taken")
    box.take("a", 1)
    _send(box, "unread")
    _send(box, "queued", mode="queue")
    assert box.takeover("a") is True and box.takeover("a") is False
    assert box.marker() is None and box.queue().held == "failed"
    claimed = _hold(box, "b")
    assert claimed.outcome == "held" and _texts(claimed.reads["unanswered"]) == ["taken", "unread"]
    assert _texts(_hold(box, "b").reads["unanswered"]) == ["taken", "unread"]      # the claim replayed
    box.release("b")
    assert _hold(box, "c").reads == {}


def test_a_claim_returns_what_the_loop_has_read(box: ConversationInbox) -> None:
    _hold(box)
    _send(box, "one")
    taken = box.take("a", 1)
    reads = _hold(box).reads
    assert reads == {"1": taken} and abs(taken.at - time.time()) < 5


def test_messages_whose_turn_cannot_start_go_back_to_the_front_of_the_queue(box: ConversationInbox) -> None:
    _hold(box)
    _send(box, "last", mode="queue")
    box.close("a", 1)
    _send(box, "first")
    _send(box, "second")
    following = box.release("a")
    assert len(box.give_back(following.loop_id, "refused")) == 2
    queue = box.queue()
    assert _texts(queue.entries) == ["first", "second", "last"] and queue.held == "refused"
    assert box.marker() is None and box.give_back(following.loop_id, "refused") == []


def test_a_lost_worker_frees_the_marker(box: ConversationInbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform stores the failure of a lost worker's command; the task's row still says running."""
    _hold(box)
    monkeypatch.setattr("motet.core.distributed.task_control.get_live_task",
                        lambda *a, **k: {"status": "running", "root_command_id": "cmd-lost"})
    manager = SimpleNamespace(has_command_wait_outcome=lambda command_id, tenant_id: command_id == "cmd-lost")
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: manager)
    assert box.running() is None


@pytest.mark.parametrize("row, since, stale", [
    ({"status": "running"}, 9999, False),
    ({"status": "completed", "ended_at": 1.0}, 0, True),
    ({"status": "cancelled", "updated_at": 1.0}, 9999, True),
    (None, 5, False),
    (None, 9999, True),
])
def test_the_task_decides_whether_a_marker_is_stale(box: ConversationInbox, monkeypatch: pytest.MonkeyPatch,
                                                    row: Any, since: float, stale: bool) -> None:
    _hold(box)
    marker = box.marker()._replace(since=time.time() - since)
    monkeypatch.setattr("motet.core.distributed.task_control.get_live_task", lambda *a, **k: row)
    assert box.is_stale(marker) is stale


def test_a_stop_stores_what_was_never_read(box: ConversationInbox) -> None:
    _hold(box)
    _send(box, "never read")
    outcome, entries = box.close("a", 1, "drain")
    assert outcome == "closing" and _texts(entries) == ["never read"]


def test_content_is_sealed_and_the_queue_is_in_the_change_log(box: ConversationInbox, valkey: Any) -> None:
    logged: List[Dict[str, Any]] = []
    _hold(box)
    _send(box, "secret steer")
    _send(box, "secret queued", mode="queue")
    dump = []
    for key in valkey.scan_iter(f"{TENANT}:conversation:{box.conversation_id}:*"):
        kind = valkey.type(key)
        dump.append(str({"hash": valkey.hgetall, "list": lambda k: valkey.lrange(k, 0, -1),
                         "zset": lambda k: valkey.zrange(k, 0, -1), "string": valkey.get}[kind](key)))
    assert "secret" not in "".join(dump)
    from motet.core.records.change_log import stream_key

    for _id, fields in valkey.xrevrange(stream_key(TENANT), count=20):
        if box.conversation_id in str(fields.get("key")) or box.conversation_id == fields.get("member"):
            logged.append(fields)
    assert {f["kind"] for f in logged if f["op"] == "put"} == {"field", "zmember", "member"}
    assert "secret" not in str(logged)


def test_forget_leaves_nothing(box: ConversationInbox, valkey: Any) -> None:
    _hold(box)
    _send(box, "x")
    _send(box, "y", mode="queue")
    box.forget()
    left = [k for k in valkey.scan_iter(f"{TENANT}:conversation:{box.conversation_id}:*") if ":taken:" not in k]
    assert left == [] and not valkey.sismember(module.waiting_index_key(TENANT), box.conversation_id)
