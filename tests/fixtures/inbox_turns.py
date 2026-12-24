"""
Motet - Turns in a conversation, for tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    A turn's context without a worker, on a real Valkey: a conversation of
    its own with test sealing, messages sent to it, a slice that suspends,
    and the loop driver with scripted iterations.

Dependencies:
    - a Valkey on ``MOTET_REDIS_URL`` (tests skip without one)

Usage:
    motet = turn(conversation, "a")
    enter_conversation(motet)
    result, seen = loop(motet, [tool_step(conversation, "use tabs"), reply_step("done")])

Notes:
    - ``tests/unit/core/orchestration/conftest.py`` offers the fixtures
"""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest
import redis

from motet.core.commands import continuation as cont
from motet.core.commands.continuation import CommandSuspended
from motet.core.conversations import inbox as inbox_module
from motet.core.conversations.inbox import ConversationInbox, Owner, new_entry
from motet.core.orchestration.turn.turn_inbox import enter_conversation
from motet.core.security.encrypted_payload_store import SyncEncryptedPayloadStore
from motet.core.types import Message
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
def conversation(valkey: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    sealer = SyncEncryptedPayloadStore(service_name="inbox", redis_client=valkey, encryption_service=KeyService())
    monkeypatch.setattr(inbox_module, "_sealer", lambda: sealer)
    monkeypatch.setattr(ConversationInbox, "_client", lambda self: valkey)
    monkeypatch.setattr(ConversationInbox, "is_stale", lambda self, marker: False)
    monkeypatch.setattr(cont, "_client", lambda: valkey)
    conversation_id = f"c-{uuid.uuid4().hex[:10]}"
    yield conversation_id
    for key in valkey.scan_iter(f"{TENANT}:conversation:{conversation_id}:*"):
        valkey.delete(key)
    valkey.srem(inbox_module.waiting_index_key(TENANT), conversation_id)


@pytest.fixture
def woken(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """The commands a release resumed; their wait's outcome is stored nowhere."""
    commands: List[str] = []
    monkeypatch.setattr("motet.core.distributed.redis_command_data_manager.get_redis_command_data_manager",
                        lambda: SimpleNamespace(store_command_wait_outcome=lambda **_: True))
    monkeypatch.setattr(cont, "enqueue_resume_slice", lambda job, **_: commands.append(job["command_id"]))
    return commands


def turn(conversation_id: str, name: str, *, task: str = "", replaying: bool = False, parent: str = "",
          journal: Any = None, **extra: Any) -> Any:
    command = f"{name}-{conversation_id}"
    context = SimpleNamespace(parent_command_id=parent or None, timeout_seconds=600, metadata={}, cancel_scopes=[])
    events: List[Any] = []
    return SimpleNamespace(
        events=events, stream_event=lambda event, **fields: events.append((event, fields)), artifact_store=None,
        tenant_id=TENANT, project_id="default", principal_id="ada", conversation_id=conversation_id,
        command_id=command, task_id=task or f"task-{name}", distributed_context=context, metadata=context.metadata,
        cancel_scopes=[], replaying=replaying, _continuation_journal=journal, _suspend_supported_here=lambda: True,
        _command=SimpleNamespace(get_command_type=lambda: "core.agent_turn", distributed_context=context), **extra)


def send(conversation_id: str, text: str, mode: str = "steer") -> Any:
    entry = new_entry(OWNER, conversation_id, {"text": text})
    return ConversationInbox(TENANT, conversation_id).write(entry, loop_id=uuid.uuid4().hex, task_id="new", mode=mode)


def texts(messages: List[Any]) -> List[str]:
    return [m.content for m in messages]


def suspend(motet: Any) -> None:
    """Run ``enter_conversation`` as the command wrapper does: the slice suspends and its node is stored."""
    with pytest.raises(CommandSuspended):
        enter_conversation(motet)
    cont.finalize_suspension(motet.command_id, transport_json="{}", waiter_id="w", resume_epoch=0, tenant_id=TENANT)


def loop(motet: Any, script: List[Any], **overrides: Any) -> Any:
    """Run the driver with ``script``'s steps as its iterations; the result and the histories each one was given."""
    from unittest.mock import patch

    from motet.core.reasoning.react.agentic_loop_data import AgenticLoopData
    from motet.core.reasoning.react.loop_driver import run_agentic_loop

    seen: List[List[str]] = []
    steps = iter(script)

    def _iterate(data: Any) -> Any:
        seen.append([str(m.content) for m in data.conversation_history])
        return next(steps)(data)

    fields: Dict[str, Any] = {"input": "hello", "conversation_history": [Message(role="user", content="hello")],
                              "remaining_iterations": 5, "max_iterations": 5, "stream_key": "s", **overrides}
    with patch("motet.core.reasoning.react.agentic_loop.agentic_loop", _iterate):
        return run_agentic_loop(motet, AgenticLoopData(**fields)), seen


def tool_step(conversation_id: str = "", then: str = "", mode: str = "steer") -> Any:
    """An iteration that ran a tool; ``then`` is sent while it runs."""
    from motet.core.reasoning.react.loop_driver import agentic_loop_continue

    def step(data: Any) -> Any:
        if then:
            send(conversation_id, then, mode)
        history = [*data.conversation_history, Message(role="assistant", content="calling"),
                   Message(role="tool", content="result", tool_call_id="t1")]
        return agentic_loop_continue(data.model_copy(update={
            "conversation_history": history, "remaining_iterations": data.remaining_iterations - 1}))
    return step


def reply_step(text: str, conversation_id: str = "", then: str = "", stop_reason: str = "stop") -> Any:
    def step(data: Any) -> Any:
        if then:
            send(conversation_id, then)
        data.conversation_history.append(Message(role="assistant", content=text, reasoning_content="why"))
        return {"final_response": text, "stop_reason": stop_reason, "usage": {}}
    return step
