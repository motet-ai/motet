"""
Motet - Delivering a Person's Message to Its Conversation

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    What a chat request does in its conversation. With no turn running its
    message starts one. With one running the message joins it: the agent
    reads it before its next step, and the request is answered with that
    turn's reply. ``if_running`` asks for something else: ``interrupt`` stops
    the running turn and then runs the message, ``refuse`` answers 409, and
    ``queue`` keeps the message for a turn of its own after the running one.

    ``deliver`` decides, through the conversation's inbox, whose write script
    is one atomic step. ``joined_turn_frames`` are the frames a request reads
    whose message joined a turn. ``edit_queued``, ``delete_queued`` and
    ``send_queued`` act on a message that waits in the queue.

Dependencies:
    - motet.core.conversations.inbox: the conversation's marker, inbox and queue
    - motet.interfaces.api.shared.task_stream_sse: a running turn's frames
    - motet.core.distributed.task_control: stops the turn an ``interrupt`` names

Usage:
    delivery = await asyncio.to_thread(deliver, owner, "conv-1", messages, context, if_running=None)
    if delivery.outcome == "started":
        ...                               # run core.agent_turn as delivery.task_id, command id delivery.loop_id
    elif delivery.outcome == "joined":
        async for name, body, entry_id in joined_turn_frames(delivery):
            ...

Notes:
    - A running turn has chosen its agent, model and limits. What a joining
      request asked for beyond its message is named in ``not_applied``; a
      request for a different kind of turn (client tools, an output contract,
      a prefilled call, Continue, another agent or surface) is refused.
    - A message that arrives while a turn is storing its reply starts the
      next one, and the request follows that turn.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from typing import Any, AsyncGenerator, Dict, List, Optional, Sequence, Tuple

import structlog

from motet.core.orchestration.turn import asks
from motet.core.commands.public_errors import PublicErrorCode, PublicErrorException, public_error
from motet.core.conversations.inbox import RUNNING, ConversationInbox, Entry, Marker, Owner, Written, new_entry

logger = structlog.get_logger(__name__)

#: Asking for one of these asks for a turn of its own kind, which a running turn cannot become.
_OWN_TURN_KEYS = ("handback_tools", "handback_tool_names", "output_contract", "prefilled_tool_calls",
                  "continue_after_budget")
#: How long a request waits for a turn it interrupted to stop, and for the turn its message starts.
_STOP_WAIT_SECONDS = 60.0
_NEXT_TURN_WAIT_SECONDS = 90.0
_POLL_SECONDS = 0.1

Frame = Tuple[str, Dict[str, Any], Optional[str]]


@dataclass(frozen=True)
class Delivery:
    """What happened to a message: ``started`` (run its turn), ``joined`` a turn, or ``queued``."""

    outcome: str
    owner: Owner
    conversation_id: str
    message_id: str
    task_id: str = ""
    loop_id: str = ""
    place: int = 0
    text: str = ""
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    sent_at: float = 0.0
    not_applied: List[str] = field(default_factory=list)
    #: The last entry of the turn's stream before the message was delivered; "" when the turn is still to start.
    after_entry: str = ""

    @property
    def box(self) -> ConversationInbox:
        return ConversationInbox(self.owner.tenant_id, self.conversation_id)

    def steered_body(self) -> Dict[str, Any]:
        return {"task_id": self.task_id, "conversation_id": self.conversation_id, "message_id": self.message_id, "sender": "person", "text": self.text,
                "attachments": self.attachments, "sent_at": self.sent_at, "not_applied": self.not_applied}


def turn_running_error(marker_task_id: str, message: Optional[str] = None) -> PublicErrorException:
    return PublicErrorException(public_error(PublicErrorCode.TURN_RUNNING, message=message, task_id=marker_task_id or None))


def turn_settings(context: Dict[str, Any]) -> Dict[str, Any]:
    """What a message's own turn runs with, from the route's context; the sender's roles are read when it starts."""
    from motet.core.orchestration.turn.turn_context import split_turn_context, turn_request

    options, stamps = split_turn_context(context)
    turn_options, overrides, output_contract = turn_request(options)
    if hasattr(output_contract, "model_dump"):
        output_contract = output_contract.model_dump(mode="json", exclude_none=True)
    kept = ("surface_id", "memory_agent_scope_mode", "memory_tools_starting", "mentions")
    return {"context": turn_options.model_dump(mode="json", exclude_none=True),
            "overrides": overrides.model_dump(mode="json", exclude_none=True) if overrides else None,
            "output_contract": output_contract, "stamps": {key: stamps[key] for key in kept if key in stamps}}


def left_out(settings: Dict[str, Any]) -> List[str]:
    """The settings a running turn does not take from a message that joins it."""
    context = settings.get("context") or {}
    asked = [key for key in ("mode", "max_tools", "page_context") if context.get(key) not in (None, "auto")]
    return sorted([*asked, *(settings.get("overrides") or {})])


def _asks_for_its_own_turn(settings: Dict[str, Any]) -> bool:
    context = settings.get("context") or {}
    return bool(settings.get("output_contract")) or any(context.get(key) for key in _OWN_TURN_KEYS)


def deliver(owner: Owner, conversation_id: str, messages: Sequence[Any], context: Dict[str, Any], *,
            if_running: Optional[str] = None, asked_agent: bool = False, task_id: str = "") -> Delivery:
    """Deliver a request's last user message. Raises ``turn_running`` or ``queue_full`` (409) when it cannot be.

    ``asked_agent``: the request named its agent, so a turn another agent runs refuses it.
    """
    last = next((m for m in reversed(messages) if m.role == "user"), None)
    settings = turn_settings(context)
    agent_id = str(context.get("agent_id") or "")
    sent_at = time.time()
    # The person's own words; which conversations they mention is kept beside them, for the model to be told.
    text = asks.without_mention_note(str(last.content or "")) if last is not None else ""
    mentions = [{"conversation_id": m["conversation_id"], "title": m.get("title") or ""}
                for m in context.get("mentions") or []]
    entry = new_entry(owner, conversation_id, {"text": text, "attachments": getattr(last, "attachments", None),
                                               "turn": settings, **({"mentions": mentions} if mentions else {})},
                      agent_id=agent_id, sent_at=sent_at)
    # A request that ends with something else than a person's message has none to hand to a running turn.
    own_turn = last is None or _asks_for_its_own_turn(settings)
    return deliver_entry(owner, conversation_id, entry, text=text, sent_at=sent_at, not_applied=left_out(settings),
                         attachments=getattr(last, "attachments", None),
                         mode="queue" if if_running == "queue" else "refuse" if own_turn or if_running == "refuse"
                         else "steer", interrupt=if_running == "interrupt", agent_id=agent_id if asked_agent else "",
                         surface_id=str(context.get("surface_id") or ""), task_id=task_id)


def deliver_entry(owner: Owner, conversation_id: str, entry: Entry, *, text: str, sent_at: float,
                  not_applied: List[str], mode: str, attachments: Optional[Sequence[Dict[str, Any]]] = None,
                  interrupt: bool = False, agent_id: str = "", surface_id: str = "", task_id: str = "",
                  from_queue: bool = False) -> Delivery:
    """Write a sealed message to its conversation and say what became of it (``deliver``)."""
    box = ConversationInbox(owner.tenant_id, conversation_id)
    marker = box.running()
    if interrupt and marker is not None:
        _stop(box, marker, owner)
        marker = box.running()
        if marker is not None and marker.state != RUNNING:
            mode = "steer"  # it is storing its reply: the message starts the next turn, with all it asked for
    after = _last_entry(owner.tenant_id, marker.task_id) if marker is not None and mode == "steer" else ""
    loop_id, own_task = str(uuid.uuid4()), task_id or str(uuid.uuid4())
    wrote = box.write(entry, loop_id=loop_id, task_id=own_task, mode=mode, agent_id=agent_id, surface_id=surface_id,
                      from_queue=from_queue)
    logger.info("message_delivered", tenant_id=owner.tenant_id, conversation_id=conversation_id,
                message_id=entry.message_id, outcome=wrote.outcome, task_id=wrote.task_id, mode=mode)
    if wrote.outcome == "gone":
        raise PublicErrorException(public_error(PublicErrorCode.NOT_QUEUED))
    if wrote.outcome == "busy":
        raise turn_running_error(wrote.task_id)
    if wrote.outcome == "queue_full":
        raise PublicErrorException(public_error(PublicErrorCode.QUEUE_FULL))
    delivery = Delivery(
        outcome={"started": "started", "queued": "queued"}.get(wrote.outcome, "joined"), owner=owner,
        conversation_id=conversation_id, message_id=entry.message_id, loop_id=wrote.loop_id, place=wrote.place,
        task_id="" if wrote.outcome == "closing" else wrote.task_id, text=text, sent_at=sent_at,
        attachments=[dict(a) for a in attachments or []],
        not_applied=not_applied if wrote.outcome == "steered" else [],
        after_entry=after if marker is not None and marker.task_id == wrote.task_id else "0",
    )
    if wrote.outcome == "steered":
        _tell_the_turns_clients(delivery, wrote, marker)
        if wrote.wake:
            from motet.core.orchestration.turn.turn_inbox import wake_loop

            wake_loop(owner.tenant_id, wrote.wake)  # the turn waits for its sub-agents: it answers this first
    return delivery


def queued_message(owner: Owner, conversation_id: str, message_id: str) -> Dict[str, Any]:
    """A queued message, opened. Raises ``not_queued`` (409) once its turn has started or it was deleted."""
    for entry in ConversationInbox(owner.tenant_id, conversation_id).queue().entries:
        if entry["message_id"] == message_id and entry.get("principal_id") == owner.principal_id:
            return entry
    raise PublicErrorException(public_error(PublicErrorCode.NOT_QUEUED))


def edit_queued(owner: Owner, conversation_id: str, message_id: str, text: str) -> None:
    """Change what a queued message says; its attachments, settings and place stay."""
    found = queued_message(owner, conversation_id, message_id)
    if not ConversationInbox(owner.tenant_id, conversation_id).edit(_resealed(owner, conversation_id, found, text)):
        raise PublicErrorException(public_error(PublicErrorCode.NOT_QUEUED))


def delete_queued(owner: Owner, conversation_id: str, message_id: str) -> None:
    """Take a message off the queue."""
    queued_message(owner, conversation_id, message_id)
    if not ConversationInbox(owner.tenant_id, conversation_id).remove(message_id):
        raise PublicErrorException(public_error(PublicErrorCode.NOT_QUEUED))


def send_queued(owner: Owner, conversation_id: str, message_id: str) -> Delivery:
    """Send a queued message now: it joins the running turn, or starts one. A held queue goes on after it.

    ``queued`` when its turn may not start (the person's access or spend): the queue is held again.
    """
    from motet.core.conversations.inbox import Next
    from motet.core.orchestration.turn.turn_inbox import hand_on

    found = queued_message(owner, conversation_id, message_id)
    settings, text = dict(found.get("turn") or {}), str(found.get("text") or "")
    delivery = deliver_entry(
        owner, conversation_id, _resealed(owner, conversation_id, found, text), text=text,
        sent_at=float(found["sent_at"]), not_applied=left_out(settings), attachments=found.get("attachments"),
        mode="refuse" if _asks_for_its_own_turn(settings) else "steer", agent_id=str(found.get("agent_id") or ""),
        surface_id=str((settings.get("stamps") or {}).get("surface_id") or ""), from_queue=True)
    if delivery.outcome != "started":
        return delivery
    box = delivery.box
    task_id = hand_on(box, Next("message", delivery.loop_id, delivery.task_id),
                      principal_id=owner.principal_id, project_id=owner.project_id)
    return delivery if task_id == delivery.task_id else replace(delivery, outcome="queued", task_id="", loop_id="")


def _resealed(owner: Owner, conversation_id: str, found: Dict[str, Any], text: str) -> Entry:
    content = {"text": text, "attachments": found.get("attachments"), "turn": found.get("turn")}
    return new_entry(owner, conversation_id, content, agent_id=str(found.get("agent_id") or ""),
                     message_id=found["message_id"], sent_at=float(found["sent_at"]))


def _stop(box: ConversationInbox, marker: Marker, owner: Owner) -> None:
    """Stop the running turn and wait until it takes no more messages: the next one starts a turn after it."""
    from motet.core.distributed.task_control import get_live_task, live_task_owned_by, request_task_cancel
    from motet.core.workers.concurrency_primitives import worker_sleep

    if marker.state != RUNNING:
        return
    row = get_live_task(marker.task_id, tenant_id=owner.tenant_id)
    if row and not live_task_owned_by(row, principal_id=owner.principal_id, tenant_id=owner.tenant_id):
        raise turn_running_error(marker.task_id)
    request_task_cancel(marker.task_id, reason="interrupted by a new message", principal_id=owner.principal_id,
                        source="chat_interrupt", tenant_id=owner.tenant_id)
    deadline = time.monotonic() + _STOP_WAIT_SECONDS
    while time.monotonic() < deadline:
        now = box.running()
        if now is None or now.loop_id != marker.loop_id or now.state != RUNNING:
            return
        worker_sleep(_POLL_SECONDS)
    raise turn_running_error(marker.task_id, "The running turn did not stop in time. Try again.")


def _last_entry(tenant_id: str, task_id: str) -> str:
    from motet.core.distributed.redis_manager import get_portal_redis_client
    from motet.core.distributed.tenant_keys import task_response_stream
    from motet.core.utils.redis_decode import redis_text

    found: Any = get_portal_redis_client("turn_delivery").xrevrange(task_response_stream(tenant_id, task_id), count=1)
    return redis_text(found[0][0]) if found else "0"


def _tell_the_turns_clients(delivery: Delivery, wrote: Written, marker: Optional[Marker]) -> None:
    """Put the ``steered`` frame on the turn's stream, so every client that reads it shows the message."""
    from motet.core.distributed.task_stream import write_stream_event

    try:
        write_stream_event("steered", delivery.steered_body(), tenant_id=delivery.owner.tenant_id,
                           project_id=delivery.owner.project_id, task_id=wrote.task_id, command_id=wrote.loop_id,
                           agent_id=marker.agent_id if marker is not None else "")
    except Exception as exc:
        # The turn has the message; another client of it sees the message when it reads the history.
        logger.warning("steered_frame_not_written", task_id=wrote.task_id, message_id=delivery.message_id,
                       error=str(exc), error_type=type(exc).__name__)


def free_unstarted(delivery: Delivery) -> None:
    """The turn a message started was never dispatched to a worker: free its conversation for the next request."""
    from motet.core.orchestration.turn.turn_inbox import hand_on

    box = delivery.box
    marker = box.marker()
    if marker is None or marker.loop_id != delivery.loop_id or marker.confirmed:
        return
    logger.warning("conversation_turn_not_started", tenant_id=box.tenant_id, conversation_id=box.conversation_id,
                   task_id=delivery.task_id)
    hand_on(box, box.release(delivery.loop_id, held="failed"), principal_id=delivery.owner.principal_id,
            project_id=delivery.owner.project_id)


async def _next_turn(delivery: Delivery) -> str:
    """The task of the turn a message starts once the turn before it has stored its reply."""
    deadline = time.monotonic() + _NEXT_TURN_WAIT_SECONDS
    while time.monotonic() < deadline:
        found = await asyncio.to_thread(delivery.box.turn_of, delivery.message_id)
        if found:
            return found
        await asyncio.sleep(_POLL_SECONDS)
    raise PublicErrorException(public_error(
        PublicErrorCode.UNAVAILABLE, message="The message is saved, but its turn has not started. It waits in the queue."))


async def joined_turn_frames(delivery: Delivery) -> AsyncGenerator[Frame, None]:
    """The frames of the turn a message joined, from that point to its end.

    First ``steered``, naming the turn that reads the message: the running
    one, or the next when the running one is storing its reply. A turn that ends without having read the message hands it to the
    next one, and the frames go on with that turn's.
    """
    task_id, after = delivery.task_id, delivery.after_entry or "0"
    if not task_id:
        task_id, after = await _next_turn(delivery), "0"
    yield "steered", {**delivery.steered_body(), "task_id": task_id}, None
    while True:
        last: Optional[Frame] = None
        async with aclosing(_turn_frames(delivery, task_id, after)) as frames:
            async for frame in frames:
                if frame[0] == "steered" and frame[1].get("message_id") == delivery.message_id:
                    continue
                if frame[0] in ("end", "suspended"):
                    last = frame
                else:
                    yield frame
                    last = frame if frame[0] == "error" else last
        reader = await asyncio.to_thread(delivery.box.turn_of, delivery.message_id)
        if not reader or reader == task_id:
            if last is None:
                yield "error", public_error(PublicErrorCode.UNAVAILABLE).sse_body(), None
            elif last[0] != "error":  # an error frame went out as it came
                yield last
            return
        task_id, after = reader, "0"
        yield "task_created", {"task_id": task_id}, None


def _is_over(box: ConversationInbox, task_id: str) -> bool:
    """True when ``task_id`` runs nothing any more. A sub-agent leaves its conversation while its task goes on."""
    marker = box.running()
    if marker is not None and marker.task_id == task_id:
        return False
    return box.is_stale(Marker(loop_id="", task_id=task_id, state=RUNNING, agent_id="", surface_id="", since=0.0, confirmed=True))


async def _turn_frames(delivery: Delivery, task_id: str, after: str) -> AsyncGenerator[Frame, None]:
    """A turn's frames after an entry, to the one that ends it; ends early when its worker is lost."""
    from motet.core.distributed.task_stream import TURN_TERMINAL_EVENTS

    from .task_stream_sse import task_frames

    lost = False
    async for frame in task_frames(task_id, delivery.owner.tenant_id, start_id=after, terminal=TURN_TERMINAL_EVENTS):
        if frame is not None:
            lost = False
            yield frame
            continue
        # Nothing was written for a while: is anyone still running it?
        if await asyncio.to_thread(_is_over, delivery.box, task_id):
            if lost:
                logger.warning("joined_turn_lost", task_id=task_id, message_id=delivery.message_id)
                return
            lost = True


__all__ = ["Delivery", "Frame", "delete_queued", "deliver", "deliver_entry", "edit_queued", "free_unstarted",
           "joined_turn_frames", "left_out", "queued_message", "send_queued", "turn_running_error", "turn_settings"]
