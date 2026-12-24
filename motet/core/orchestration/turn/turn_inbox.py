"""
Motet - A Turn and Its Conversation's Inbox

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    The turn's side of the conversation's marker and inbox
    (``motet.core.conversations.inbox``). A turn enters its conversation
    before it reads any history, reads the messages people send while it
    works, and leaves once its row is stored, which starts what comes next.

    ``enter_conversation`` claims the marker. A turn that is part of the one
    holding it (the same task: a handoff, a workflow step, a tool's nested
    turn) is a guest: it holds nothing and reads no messages. A turn that
    finds another turn running waits for it: a resumable command ends its
    slice and is resumed by the turn that releases the marker, any other
    caller polls.

    ``TurnInbox.take`` and ``close`` are the loop's reads; a message's files
    become content parts as a turn's own do, and a ``steer_taken`` frame
    tells the clients which messages the loop has. ``settle`` (the
    turn stored its row, or suspended) and ``abandon`` (it was stopped or
    failed) release the marker and start the next turn (``hand_on``): a
    message that arrived too late to be read, a turn that waited, or a
    queued message.

    A loop that started work in the background
    (``background_work``) does not close while one still runs. It
    waits on its inbox: a resumable turn ends its slice, and whoever writes
    the next entry wakes it (``wake_loop``); any other polls. When all of
    them wait for an approval, ``close`` says so (``approvals``) and the
    turn suspends.

Dependencies:
    - motet.core.conversations.inbox: the marker, the inbox and their scripts
    - motet.core.commands.continuation: the wait of a turn whose conversation is busy
    - motet.core.commands.builtin.conversation_turn: starts a message's turn on the platform worker

Usage:
    from motet.core.orchestration.turn.turn_inbox import enter_conversation

    inbox = enter_conversation(motet, agent_id="core.default")
    for message in inbox.take():          # at the head of each loop iteration
        history.append(message)
    next_task_id = inbox.settle()         # after the turn's row is stored

Notes:
    - The loop's id is the turn's command id, which every slice of a
      resumable turn shares, so claiming again on a resumed slice finds the
      marker its own.
    - Reads are numbered in the order the loop makes them. A replayed slice
      gets a recorded read back from the claim and never reads the inbox for
      one that returned nothing the first time.
    - Entering and leaving are not journaled calls: a claim is idempotent and
      a release runs after the turn's last journaled call.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import structlog

from motet.core.conversations.inbox import (
    MARKER_TTL_SECONDS, SENDER_PARENT, SENDER_PERSON, SENDER_RUNTIME, WORK_WAITING, ConversationInbox, Next, Read,
)
from motet.core.types import INBOX_METADATA_KEY, Message, TextPart

logger = structlog.get_logger(__name__)

#: The journal's name for a turn's wait for its conversation.
WAIT_COMMAND_TYPE = "core.await_conversation"
#: How long a suspended turn counts as waiting (an approval lives 24 hours).
SUSPENDED_SECONDS = 24 * 3600
_POLL_SECONDS = 1.0
#: How often a loop that polls for its background work looks for sub-agents whose worker was lost.
_LOST_CHECK_POLLS = 30
#: How a message from the agent that started a sub-agent begins, for the sub-agent's model.
PARENT_NOTE = "[From the agent that gave you this task, not from the person]"

#: Loop stops that are no reply to the person, and why the queued messages behind the turn then wait for them.
_LIMIT_STOPS = frozenset({"max_iterations", "max_model_calls", "max_cost", "max_prompt_tokens", "max_tool_time", "stalled"})


def hold_reason(stop_reason: Any) -> str:
    """Why a turn that ended with ``stop_reason`` holds the queue; empty when it ended with a reply."""
    reason = str(stop_reason or "")
    if reason in _LIMIT_STOPS:
        return "limit"
    return {"error": "failed", "auth_required": "auth_required"}.get(reason, "")


class ConversationBusy(RuntimeError):
    """Another turn ran in the conversation for as long as this one could wait."""


def inbox_message(entry: Dict[str, Any], *, at: float, answered: bool = True) -> Message:
    """An inbox entry as the message the model reads and the turn's row stores.

    What the person did not write says so in its text, which every later reader of the history sees: a parent's
    message here, a ``runtime`` entry in the notice it was written with (``background_work``).
    """
    about: Dict[str, Any] = {"sender": str(entry.get("sender") or ""), "message_id": str(entry["message_id"]),
                             "sent_at": float(entry.get("sent_at") or at), "at": at}
    if not answered:
        about["answered"] = False
    mentions = entry.get("mentions") if about["sender"] == SENDER_PERSON else None
    text = str(entry.get("text") or "")
    if mentions:
        from motet.core.orchestration.turn.asks import with_mention_note

        about["mentions"] = [str(m["conversation_id"]) for m in mentions]
        text = with_mention_note(text, [{"id": m["conversation_id"], "title": m.get("title")} for m in mentions])
    if about["sender"] == SENDER_PARENT:
        text = f"{PARENT_NOTE}\n{text}"
    return Message(role="user", content=text, attachments=entry.get("attachments") or None,
                   metadata={INBOX_METADATA_KEY: about})


def message_frame(entry: Dict[str, Any]) -> Dict[str, Any]:
    """An inbox entry as the ``steer_taken`` frame shows it to a client."""
    return {"message_id": str(entry["message_id"]), "sender": str(entry.get("sender") or ""),
            "text": str(entry.get("text") or ""), "sent_at": float(entry.get("sent_at") or 0),
            "attachments": [dict(a) for a in entry.get("attachments") or []]}


def with_attachment_content(motet: Any, message: Message) -> Message:
    """``message`` with its files' text and images as content parts, as a turn's own message has them."""
    if not message.attachments:
        return message
    from motet.core.orchestration.context.attachment_content import AttachmentContentProvider
    from motet.core.orchestration.context.types import ContextPipelineState

    try:
        AttachmentContentProvider().apply(ContextPipelineState(messages=[message]), data=None, motet=motet, logger=logger)
    except Exception as exc:
        logger.error("inbox_attachments_unreadable", error=str(exc), error_type=type(exc).__name__, exc_info=True)
        message.content_parts = [TextPart(text=str(message.content or "")),
                                 TextPart(text="[The files attached to this message could not be read.]")]
    return message


def _message_key(message: Message) -> Any:
    about = (message.metadata or {}).get(INBOX_METADATA_KEY) or {}
    return about.get("message_id") or (about.get("at"), message.role, message.content)


class TurnInbox:
    """What a turn holds in its conversation; one that holds nothing reads nothing and releases nothing."""

    def __init__(self, box: Optional[ConversationInbox] = None, *, motet: Any = None, loop_id: str = "",
                 held: bool = False, reads: Optional[Dict[str, Read]] = None) -> None:
        self._box, self._motet, self._loop_id = box, motet, loop_id
        self._reads = dict(reads or {})
        self._number = 0
        self.held = held
        #: The record of what the loop starts in the background; a resumed turn goes on with the one it had.
        self.work_id = loop_id
        #: Results of that work the loop has read and not yet taken in (``pop_results``).
        self._results: List[Dict[str, Any]] = []
        #: How much of that work had no result at the last read that returned something. Recorded with the read, so a
        #: turn that runs through its steps again decides as it did.
        self.work_left = 0
        #: Set by ``close`` when all that is out waits for an approval: what is known about each, by item.
        self.approvals: Dict[str, Dict[str, Any]] = {}
        #: The messages the loop read, in order, and the replies it had finished when more arrived.
        self.taken: List[Message] = []
        left = self._reads.get("unanswered")
        #: Messages an earlier turn was sent and never answered: this turn's row stores them, before its own.
        self.unanswered: List[Message] = [inbox_message(e, at=left.at, answered=False) for e in left.entries] if left else []

    def _messages(self, read: Optional[Read]) -> List[Message]:
        """What the loop read, with each message's files as the model reads them; tells the clients it was taken."""
        found = [inbox_message(e, at=read.at) for e in read.entries] if read else []
        if read and found:
            self.work_left = read.work_left
            self.taken.extend(found)
            for message in found:
                with_attachment_content(self._motet, message)
            conversation_id = self._box.conversation_id if self._box else ""
            self._results.extend(e for e in read.entries if e.get("sender") == SENDER_RUNTIME)
            # A result of the loop's own work is not a message in the chat: its card shows it.
            shown = [message_frame(e) for e in read.entries if e.get("sender") != SENDER_RUNTIME]
            if shown:
                self._motet.stream_event("steer_taken", conversation_id=conversation_id, messages=shown)
        return found

    def pop_results(self) -> List[Dict[str, Any]]:
        """The results of background work read since the last call, for the loop's cards, caches and cost."""
        found, self._results = self._results, []
        return found

    # -- background work -----------------------------------------------------------------------------------------

    def loop_ref(self) -> Optional[Dict[str, str]]:
        """What a tool call needs to start or reach this loop's background work; None when the loop holds nothing."""
        return {"loop_id": self._loop_id, "work_id": self.work_id} if self.held and self._box is not None else None

    def open_work(self) -> str:
        """The id of the loop's work record when it started something in the background, else ''."""
        marker = self._box.marker() if self.held and self._box is not None else None
        return marker.work if marker is not None and marker.loop_id == self._loop_id else ""

    def adopt(self, work_id: str) -> None:
        """This turn resumes one that had started background work: its loop reads the results from here on."""
        if work_id and self.held and self._box is not None:
            self.work_id = work_id
            self._box.adopt_work(self._loop_id, work_id)

    def park(self, link: Dict[str, Any]) -> bool:
        """The turn suspends until a sub-agent's approval is decided (``link`` resumes it); True when a result is there."""
        return self._box is not None and self._box.park_work(self.work_id, link)

    def take(self) -> List[Message]:
        """The messages that arrived since the last read, oldest first."""
        if not self.held or self._box is None:
            return []
        self._number += 1
        recorded = self._reads.get(str(self._number))
        if recorded is None and getattr(self._motet, "replaying", False) is True:
            return []  # this read returned nothing when it first ran
        return self._messages(recorded or self._box.take(self._loop_id, self._number, work_id=self.work_id))

    def close(self, *, reopen: bool = True, reply: Optional[Message] = None, last: bool = False) -> List[Message]:
        """The loop ended with ``reply``. Messages that arrived in time come back, and the loop goes on.

        With none the marker closes. ``reopen=False`` (the turn suspends, or stopped at a limit) leaves them for
        the next turn. While background work is out this waits for the next entry instead, or, for a loop with one
        step left (``last``), until all of it is done; when all of it waits for an approval it returns nothing and
        ``approvals`` says so, with the conversation still held.
        """
        if not self.held or self._box is None:
            return []
        self._number += 1
        self.approvals = {}
        outcome, read = self._close(self._box, "leave" if not reopen else "last" if last else "open")
        if outcome == "approval":
            self.approvals = {item: row.about for item, row in self._box.work(self.work_id).items()
                              if row.state == WORK_WAITING}
        if outcome == "lost":
            self._lose()
        if outcome != "reopened" or read is None:
            return []
        self.keep_reply(reply, at=read.at)
        return self._messages(read)

    def keep_reply(self, reply: Optional[Message], *, at: float) -> None:
        """The person saw this reply before the loop went on: the turn's row keeps it in its place."""
        if reply is not None and str(reply.content or "").strip():
            reply.metadata = {**(reply.metadata or {}), INBOX_METADATA_KEY: {"at": at}}
            self.taken.append(reply)

    def _close(self, box: ConversationInbox, mode: str) -> Tuple[str, Optional[Read]]:
        """Ask to close until the loop may: it waits for its background work as long as that says ``working``."""
        journal, polls = getattr(self._motet, "_continuation_journal", None), 0
        while True:
            _skip_waits(journal)
            outcome, read = box.close(self._loop_id, self._number, mode, work_id=self.work_id)
            if outcome != "working":
                return outcome, read
            if polls % _LOST_CHECK_POLLS == 0:
                from motet.core.orchestration.turn.background_work import fail_lost

                if fail_lost(box, self.work_id):
                    continue
            if journal is not None and self._motet._suspend_supported_here():
                logger.info("turn_waits_for_background_work", conversation_id=box.conversation_id, loop_id=self._loop_id)
                _suspend(self._motet, journal, box, self._loop_id,
                         lambda wait: box.close(self._loop_id, self._number, mode, work_id=self.work_id,
                                                wake=wait)[0] == "working")
            polls += 1
            _poll(self._motet, float("inf"))

    def with_unanswered(self, history: List[Message]) -> List[Message]:
        """``history`` with what an earlier turn never answered, before the message that started this turn."""
        if not self.unanswered:
            return history
        at = max((i for i, m in enumerate(history) if m.role == "user"), default=len(history))
        left = [with_attachment_content(self._motet, message) for message in self.unanswered]
        return [*history[:at], *left, *history[at:]]

    def with_taken(self, history: List[Message]) -> List[Message]:
        """``history`` with what the loop read and answered while it ran, for the turn's row."""
        have = {_message_key(m) for m in history}
        return [*history, *(m for m in [*self.unanswered, *self.taken] if _message_key(m) not in have)]

    def drain(self) -> List[Message]:
        """What the loop never read, for the row of a turn that was stopped.

        A resumed slice the stop ends before it reads again has not come to its earlier reads: they are taken up
        here, so the row has them too.
        """
        if not self.held or self._box is None:
            return []
        for number in sorted(int(key) for key in self._reads if key.isdigit() and int(key) > self._number):
            earlier = self._reads[str(number)]
            self.taken.extend(inbox_message(e, at=earlier.at) for e in earlier.entries)
            self._number = number
        self._number += 1
        read = self._box.close(self._loop_id, self._number, "drain", work_id=self.work_id)[1]
        found = [inbox_message(e, at=read.at, answered=False) for e in read.entries] if read else []
        self.taken.extend(found)
        return found

    def settle(self, *, held: str = "", suspension_id: str = "") -> Optional[str]:
        """The turn's row is stored: release the conversation and start what comes next; the next turn's task id.

        ``held`` names why the turn ended without a reply (its queued messages wait for the person).
        ``suspension_id`` is the checkpoint of a turn that waits for an approval or a client's tool.
        """
        return self._leave(held=held, suspension_id=suspension_id, keep_unanswered=False)

    def abandon(self, *, stored: bool) -> Optional[str]:
        """The turn was stopped (``stored``: its row holds its messages) or failed: release the conversation."""
        if self.held and not stored:
            self.drain()
        return self._leave(held="stopped" if stored else "failed", suspension_id="", keep_unanswered=not stored)

    def _leave(self, *, held: str, suspension_id: str, keep_unanswered: bool) -> Optional[str]:
        if not self.held or self._box is None:
            return None
        self.held = False
        try:
            until = time.time() + SUSPENDED_SECONDS if suspension_id else 0.0
            nxt = self._box.release(self._loop_id, held=held, keep_unanswered=keep_unanswered,
                                    suspension_id=suspension_id, suspended_until=until, work_id=self.work_id)
            if nxt.work_left and not suspension_id:
                self._stop_work(nxt.work_left)
            return hand_on(self._box, nxt, principal_id=str(getattr(self._motet, "principal_id", None) or ""),
                           project_id=str(getattr(self._motet, "project_id", None) or ""))
        except Exception as exc:
            # The turn itself is done. The marker names an ended task, so the next writer or the sweep frees it.
            logger.error("conversation_release_failed", tenant_id=self._box.tenant_id,
                         conversation_id=self._box.conversation_id, loop_id=self._loop_id, error=str(exc),
                         error_type=type(exc).__name__, exc_info=True)
            return None

    def _stop_work(self, work_left: int) -> None:
        """The turn ended (Stop, a limit, a failure) with sub-agents still at work: nothing will read them."""
        from motet.core.distributed.task_control import request_scope_cancel

        logger.info("background_work_stopped", loop_id=self._loop_id, work_id=self.work_id, work_left=work_left)
        request_scope_cancel(work_scope(self.work_id), reason="the turn that started it ended", source="turn_ended",
                             tenant_id=self._box.tenant_id if self._box else "",
                             principal_id=str(getattr(self._motet, "principal_id", None) or ""))

    def _lose(self) -> None:
        self.held = False
        logger.warning("conversation_marker_lost", conversation_id=self._box.conversation_id if self._box else "",
                       loop_id=self._loop_id)


def work_scope(work_id: str) -> str:
    """The cancel scope of everything a loop starts in the background."""
    return f"work:{work_id}"


def turn_inbox(motet: Any) -> TurnInbox:
    """The inbox of the turn running in ``motet``; one that holds nothing when the turn has none."""
    found = getattr(motet, "_turn_inbox", None)
    return found if isinstance(found, TurnInbox) else TurnInbox()


def enter_conversation(motet: Any, *, agent_id: str = "", surface_id: str = "", suspension_id: str = "",
                       wait_seconds: Optional[float] = None, listed_in: str = "") -> TurnInbox:
    """Claim the conversation for the turn running in ``motet``, waiting for another turn to end first.

    ``listed_in`` is the parent's work record that lists a sub-agent running in the background.
    ``suspension_id`` is the checkpoint a resumed turn continues from. ``wait_seconds`` is how long a turn that
    cannot suspend may wait (its command's timeout unless given).
    """
    tenant_id = str(getattr(motet, "tenant_id", None) or "")
    conversation_id = str(getattr(motet, "conversation_id", None) or "")
    if not tenant_id or not conversation_id or _in_workflow_step(motet):
        inbox = TurnInbox()
    else:
        box = ConversationInbox(tenant_id, conversation_id)
        inbox = _enter(motet, box, {"agent_id": agent_id, "surface_id": surface_id, "suspension_id": suspension_id,
                                    "listed_in": listed_in},
                       _wait_limit(motet, wait_seconds))
    motet._turn_inbox = inbox
    return inbox


def _in_workflow_step(motet: Any) -> bool:
    """A workflow step's loop runs beside its siblings in a conversation it does not own."""
    metadata = getattr(motet, "metadata", None)
    return bool(getattr(getattr(motet, "distributed_context", None), "parent_command_id", None)
                and isinstance(metadata, dict) and metadata.get("current_workflow_run_id"))


def _wait_limit(motet: Any, wait_seconds: Optional[float]) -> float:
    if wait_seconds is not None:
        return wait_seconds
    from motet.core.commands.continuation import DEFAULT_DEADLINE_SECONDS

    timeout = getattr(getattr(motet, "distributed_context", None), "timeout_seconds", None)
    return float(timeout or DEFAULT_DEADLINE_SECONDS)


def _enter(motet: Any, box: ConversationInbox, about: Dict[str, Any], wait_seconds: float) -> TurnInbox:
    loop_id, task_id = str(motet.command_id), str(motet.task_id or "")
    journal = getattr(motet, "_continuation_journal", None)
    deadline = time.time() + wait_seconds
    while True:
        _skip_waits(journal)
        claimed = box.claim(loop_id=loop_id, task_id=task_id, **about)
        if claimed.outcome == "busy" and box.running() is None:
            continue  # the marker was a lost turn's, and is free now
        if claimed.outcome == "held":
            return TurnInbox(box, motet=motet, loop_id=loop_id, held=True, reads=claimed.reads)
        if claimed.outcome == "guest":
            return TurnInbox()
        if getattr(motet, "replaying", False) is True:
            # This turn held the marker in an earlier slice and lost it (it was stopped, or taken for dead).
            logger.warning("conversation_marker_lost", conversation_id=box.conversation_id, loop_id=loop_id)
            return TurnInbox()
        logger.info("turn_waits_for_conversation", conversation_id=box.conversation_id, loop_id=loop_id,
                    running_task_id=claimed.task_id)
        if journal is not None and motet._suspend_supported_here():
            _suspend(motet, journal, box, loop_id, lambda wait: box.claim(
                loop_id=loop_id, task_id=task_id, wait=wait, **about).outcome == "waiting")
        _poll(motet, deadline)


def _poll(motet: Any, deadline: float) -> None:
    from motet.core.orchestration.turn.runtime import raise_if_turn_cancelled
    from motet.core.workers.concurrency_primitives import worker_sleep

    raise_if_turn_cancelled(motet)
    if time.time() >= deadline:
        raise ConversationBusy("Another turn is running in this conversation, and it did not end in time")
    worker_sleep(_POLL_SECONDS)


def _skip_waits(journal: Any) -> None:
    """Pass over the journal's record that earlier slices waited here."""
    while journal is not None and journal.next_is(WAIT_COMMAND_TYPE):
        journal.lookup(journal.next_index(), "do", WAIT_COMMAND_TYPE)


def _suspend(motet: Any, journal: Any, box: ConversationInbox, loop_id: str,
             waits: Callable[[Dict[str, Any]], bool]) -> None:
    """End this slice; ``wake_loop`` with what ``waits`` was given resumes it. Always raises ``CommandSuspended``.

    ``waits`` lists the wait (for the conversation, or for the inbox's next entry); False when there is nothing to
    wait for any more.

    A suspended turn holds no worker, so it waits as long as a marker can live (a turn waiting for an approval
    has released its own), not only for its command's timeout.
    """
    from motet.core.commands import continuation as cont

    child_id = f"conversation-wait-{uuid.uuid4()}"
    journal.record_awaiting(journal.next_index(), "do", WAIT_COMMAND_TYPE, [child_id])
    # The node exists before the wait is listed, so what ends the wait at once has something to resume.
    cont.create_provisional_node(
        loop_id, barrier=1, child_command_ids=[child_id], tenant_id=box.tenant_id,
        project_id=getattr(motet, "project_id", None), cancel_scopes=list(getattr(motet, "cancel_scopes", None) or []),
        command_type=str(motet._command.get_command_type()), deadline_at=time.time() + RESUME_WAIT_SECONDS,
    )
    wait = {"command_id": loop_id, "child_id": child_id, "project_id": str(getattr(motet, "project_id", None) or "")}
    if not waits(wait):
        wake_loop(box.tenant_id, wait)  # it is over already: the slice resumes at once
    raise cont.CommandSuspended()


def wake_loop(tenant_id: str, wait: Dict[str, Any]) -> bool:
    """Resume a turn that waits for its conversation or on its inbox; False when it is gone (past its deadline)."""
    from motet.core.commands import continuation as cont
    from motet.core.distributed.redis_command_data_manager import get_redis_command_data_manager

    command_id, child_id = str(wait["command_id"]), str(wait["child_id"])
    if cont.load_node(command_id, tenant_id) is None:
        return False
    get_redis_command_data_manager().store_command_wait_outcome(
        command_id=child_id, tenant_id=tenant_id, project_id=wait.get("project_id") or None,
        envelope={"status": "completed", "command_id": child_id, "command_type": WAIT_COMMAND_TYPE,
                  "result": {"status": "success", "data": {}}},
    )
    job = cont.on_child_complete(command_id, child_id, tenant_id)
    if job is not None:
        cont.enqueue_resume_slice(job)
    node = cont.load_node(command_id, tenant_id)
    return node is not None and node.get("status") != "cancelled"


def hand_on(box: ConversationInbox, nxt: Next, *, principal_id: str, project_id: str) -> Optional[str]:
    """Start what a release handed the conversation to; the task id of the turn that runs next, or None."""
    while nxt.kind in ("message", "turn"):
        if nxt.kind == "turn" and wake_loop(box.tenant_id, dict(nxt.payload or {})):
            return nxt.task_id
        if nxt.kind == "message" and _start_message_turn(box, nxt, principal_id=principal_id, project_id=project_id):
            return nxt.task_id
        # That turn is gone or could not start: on to the next one.
        nxt = box.release(nxt.loop_id if nxt.kind == "turn" else "")
    return None


def _start_message_turn(box: ConversationInbox, nxt: Next, *, principal_id: str, project_id: str) -> bool:
    """Start a message's turn as the platform; False when it could not be, and the message waits in the queue."""
    from motet.core.commands.builtin.conversation_turn import (
        StartConversationTurnData, conversation_turn_start, start_conversation_turn,
    )
    from motet.core.distributed.task_control import get_live_task
    from motet.core.workers.platform_request import ask_platform
    from motet.core.workers.worker_assignment import ASSIGNMENT_PLATFORM, get_worker_assignment

    try:
        # Only the platform worker reads people's roles; a seat and the API ask it.
        if get_worker_assignment() == ASSIGNMENT_PLATFORM:
            return start_conversation_turn(box, nxt.loop_id, nxt.task_id)
        answer = ask_platform(
            conversation_turn_start, StartConversationTurnData(conversation_id=box.conversation_id,
                                                               loop_id=nxt.loop_id, turn_task_id=nxt.task_id),
            tenant_id=box.tenant_id, project_id=project_id, principal_id=principal_id,
        )
        return bool(answer.get("started"))
    except Exception as exc:
        started = get_live_task(nxt.task_id, tenant_id=box.tenant_id) is not None
        logger.error("conversation_next_turn_failed", conversation_id=box.conversation_id, task_id=nxt.task_id,
                     started=started, error=str(exc), error_type=type(exc).__name__, exc_info=True)
        if not started:
            box.give_back(nxt.loop_id, "failed")
        return started


def sweep_waiting_conversations() -> int:
    """Start turns that wait in a conversation whose turn is gone (its worker was lost); how many were started.

    Where a turn waits for sub-agents it started, one whose worker was lost is failed, so the turn hears of it.
    """
    from motet.core.orchestration.turn.background_work import fail_lost
    from motet.core.distributed.redis_manager import get_portal_redis_client
    from motet.core.distributed.tenant_valkey_sleep import skipped_tenant
    from motet.core.tenancy.tenant_projection import scan_each_tenant
    from motet.core.utils.redis_decode import redis_text

    client, started = get_portal_redis_client("conversation_inbox"), 0
    for raw in scan_each_tenant(client, "conversation:waiting_index"):
        key = redis_text(raw)
        tenant_id = key.split(":", 1)[0]
        for member in client.smembers(key) or []:
            box = ConversationInbox(tenant_id, redis_text(member))
            try:
                marker = box.running()
                if marker is not None and marker.work:
                    fail_lost(box, marker.work)
                elif marker is None:
                    started += hand_on(box, box.release(""), principal_id="", project_id="") is not None
            except Exception as exc:
                if skipped_tenant(exc, what="conversation sweep", tenant_id=tenant_id):
                    break
                logger.error("conversation_sweep_failed", tenant_id=tenant_id, conversation_id=box.conversation_id,
                             error=str(exc), error_type=type(exc).__name__, exc_info=True)
    return started


#: How long a resumed turn may wait for a newer one: as long as an approval's checkpoint lives.
RESUME_WAIT_SECONDS = float(MARKER_TTL_SECONDS)


__all__ = [
    "PARENT_NOTE", "RESUME_WAIT_SECONDS", "WAIT_COMMAND_TYPE", "ConversationBusy", "TurnInbox",
    "enter_conversation", "hand_on", "hold_reason", "inbox_message", "sweep_waiting_conversations", "turn_inbox",
    "wake_loop", "with_attachment_content", "work_scope",
]
