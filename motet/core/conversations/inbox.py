"""
Motet - Conversation Inbox

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Which loop runs in a conversation, the messages waiting for it, and what
    runs next. At most one loop runs in a conversation at a time: it holds
    the conversation's marker (``{T}:conversation:<id>:active_turn``: the
    loop's id, its ``task_id``, and its state, ``running`` or ``closing``).
    A person's message sent meanwhile goes into the conversation's inbox,
    which only the marker's holder reads.

    Every change is one Lua script on the conversation's keys, so a message
    is always read by the running loop or starts the next turn:

    - ``write``: a message steers the running turn, claims a free
      conversation for a new turn, or joins the queue.
    - ``claim``: a turn takes the marker, finds it is part of the turn that
      holds it (same task), or is added to the turns that wait.
    - ``take``: the holder's read of the inbox, under the read's number; a
      repeated read returns what it returned before.
    - ``close``: the loop ended. A message that arrived in time comes back
      and the loop goes on; otherwise the marker is ``closing``.
    - ``release``: the turn's row is stored. The marker goes to what comes
      next (messages that arrived while it closed, then waiting turns in
      order) or is deleted.
    - ``takeover``: a marker whose task is gone is freed; what its loop took
      and never answered is kept for the next turn to store.
    - ``give_back``: a message's turn could not be started; its messages
      wait at the front of the queue for the person.
    - ``open_work``, ``post_work``, ``adopt_work``, ``park_work``: what the
      loop started in the background (sub-agents). Each result is kept in
      the loop's work record (``{T}:conversation:<id>:work:<work id>``)
      before it goes to the inbox, and only that loop, or the one that
      resumes its turn, reads it.

Dependencies:
    - motet.core.distributed.inbox_scripts: the scripts
    - motet.core.distributed.redis_manager: the portal-aware Valkey client
    - motet.core.distributed.task_control: whether a marker's task still runs
    - motet.core.security.encrypted_payload_store: seals message content
    - motet.core.records.change_log: queued messages survive a lost Valkey

Usage:
    from motet.core.conversations.inbox import ConversationInbox, new_entry

    box = ConversationInbox("acme", "conv-1")
    wrote = box.write(new_entry(owner, "conv-1", {"text": "use tabs"}), loop_id=loop, task_id=task)
    if wrote.outcome == "steered":
        ...                                   # wrote.task_id is the turn that will read it

Notes:
    - The text, attachments and settings of a message are sealed under the
      tenant's key, bound to the conversation and the message id; the
      message id, sender, agent id and time are not.
    - A marker a route claimed lives ``ROUTE_CLAIM_SECONDS`` until the turn's
      worker confirms it. After that the task's status decides whether it is
      stale, and ``MARKER_TTL_SECONDS`` is only the backstop.
    - Queued messages are held (``held``) after a turn that ended without a
      reply, until the person sends one or deletes them.
    - Who wrote an entry is its ``sender``: ``person``; ``parent``, the agent
      that started this sub-agent; or ``runtime``, the result of work the
      loop started. The last two are for one loop: they never start a turn
      and never wait for the next one.
    - A sub-agent runs under its parent's task. When its parent has one work
      record that lists it (``listed_in`` on its marker), that record says
      whether it still runs, since the parent's task ends when the parent
      waits for an approval.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

import structlog

from motet.core.distributed import inbox_scripts
from motet.core.distributed.tenant_keys import tenant_key
from motet.core.types import SENDER_PARENT, SENDER_PERSON, SENDER_RUNTIME
from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

_SERVICE = "conversation_inbox"
#: How long a marker a route claimed lives until the turn's worker confirms it.
ROUTE_CLAIM_SECONDS = 60
#: The backstop for a marker, an inbox and a wait whose task record is lost (an approval's checkpoint lives as long).
MARKER_TTL_SECONDS = 26 * 3600
#: How long the turn that answers a message can be looked up by the message's id.
RECEIPT_TTL_SECONDS = 26 * 3600
#: A confirmed marker whose task has no record is stale after this long.
NO_RECORD_GRACE_SECONDS = 120
#: The most messages that wait in one conversation's queue.
QUEUE_MAX = 10
QUEUE_TTL_SECONDS = 30 * 86400
CHANGE_FAMILY = "turn"

RUNNING, CLOSING = "running", "closing"
#: Where an item of a loop's background work stands.
WORK_RUNNING, WORK_WAITING, WORK_DONE = "running", "waiting", "done"


def _logical(conversation_id: str, name: str) -> str:
    return f"conversation:{conversation_id}:{name}"


def waiting_index_key(tenant_id: str) -> str:
    """The tenant's conversations that have waiting turns or queued messages (a set of ids)."""
    return tenant_key(tenant_id, "conversation:waiting_index")


@dataclass(frozen=True)
class Owner:
    """Whose conversation it is: what a message is sealed for, and who its turn runs as."""

    tenant_id: str
    project_id: str
    principal_id: str


@dataclass(frozen=True)
class Entry:
    """A message as the inbox holds it: its public part and its sealed content."""

    message_id: str
    stored: str


class Marker(NamedTuple):
    """The loop that runs in a conversation."""

    loop_id: str
    task_id: str
    state: str
    agent_id: str
    surface_id: str
    since: float
    confirmed: bool
    #: The work record of the loop, when it started something in the background.
    work: str = ""
    #: What wakes the loop while it waits on its inbox.
    wait: Optional[Dict[str, Any]] = None
    #: The parent's work record that lists this loop, as ``<conversation id>:<work id>``.
    listed_in: str = ""


class Written(NamedTuple):
    """What a write did: ``started``, ``steered``, ``closing``, ``queued``, ``queue_full``, ``busy``, ``gone`` or ``idle``.

    ``wake`` is set when the loop that will read the message waits on its inbox: the caller wakes it
    (``turn_inbox.wake_loop``).
    """

    outcome: str
    loop_id: str = ""
    task_id: str = ""
    place: int = 0
    wake: Optional[Dict[str, Any]] = None


class WorkItem(NamedTuple):
    """One thing a loop started in the background: its state, and what is known about it (ids and times)."""

    state: str
    about: Dict[str, Any]


class Read(NamedTuple):
    """What one read of the inbox returned, and when it happened."""

    at: float
    entries: Tuple[Dict[str, Any], ...]
    #: How much the loop had started in the background that had no result when this was read.
    work_left: int = 0


class Claimed(NamedTuple):
    """A claim's outcome: ``held``, ``guest``, ``waiting`` or ``busy``. ``reads`` is what the loop has read so far, by
    the read's number (``start``: the message that started the turn; ``unanswered``: what a lost turn left)."""

    outcome: str
    loop_id: str = ""
    task_id: str = ""
    reads: Dict[str, Read] = {}


class Next(NamedTuple):
    """What a release hands the marker to: ``message``, ``turn``, or nothing (``free``, ``lost``, ``busy``)."""

    kind: str
    loop_id: str = ""
    task_id: str = ""
    payload: Optional[Dict[str, Any]] = None
    #: How much the loop that let go had in the background without a result.
    work_left: int = 0


@dataclass
class QueueState:
    """A conversation's queued messages in order, and why they are held (empty when they are not)."""

    entries: List[Dict[str, Any]] = field(default_factory=list)
    held: str = ""


def new_message_id() -> str:
    return f"msg_{uuid.uuid4().hex}"


def _seal_key(tenant_id: str, conversation_id: str, message_id: str) -> str:
    return tenant_key(tenant_id, _logical(conversation_id, f"message:{message_id}"))


def _isolation(owner: Owner) -> Any:
    from motet.core.security.encrypted_payload_store import IsolationContext

    return IsolationContext(tenant_id=owner.tenant_id, principal_id=owner.principal_id or None,
                            project_id=owner.project_id or None)


def _sealer() -> Any:
    from motet.core.security.encrypted_payload_store import get_sync_encrypted_payload_store

    return get_sync_encrypted_payload_store(_SERVICE)


def new_entry(owner: Owner, conversation_id: str, content: Dict[str, Any], *, sender: str = SENDER_PERSON,
              agent_id: str = "", message_id: Optional[str] = None, sent_at: Optional[float] = None,
              item: str = "") -> Entry:
    """Seal a message for the conversation. ``content``: ``text``, ``attachments`` and, for a turn it may start, ``turn``.

    ``item`` names the background work a ``runtime`` entry is the result of.
    """
    from motet.core.security.encryption_contexts import EncryptionContext

    mid = message_id or new_message_id()
    sealed = _sealer().seal_json(
        key=_seal_key(owner.tenant_id, conversation_id, mid), payload=json.loads(json.dumps(content, default=str)),
        isolation=_isolation(owner), context=EncryptionContext.TURN_CHECKPOINT.value,
    )
    outer = {"message_id": mid, "sender": sender, "agent_id": agent_id or "", "sent_at": sent_at or time.time(),
             "project_id": owner.project_id, "principal_id": owner.principal_id, "sealed": sealed}
    if item:
        outer["item"] = item
    return Entry(message_id=mid, stored=json.dumps(outer, separators=(",", ":")))


def open_entry(tenant_id: str, conversation_id: str, stored: Any) -> Dict[str, Any]:
    """A stored message with its content: ``message_id``, ``sender``, ``sent_at``, ``text``, ``attachments``, ``turn``."""
    from motet.core.security.encryption_contexts import EncryptionContext

    outer = json.loads(redis_text(stored))
    owner = Owner(tenant_id, str(outer.get("project_id") or ""), str(outer.get("principal_id") or ""))
    content = _sealer().decrypt_json(
        key=_seal_key(tenant_id, conversation_id, str(outer["message_id"])), data=outer["sealed"],
        isolation=_isolation(owner), context=EncryptionContext.TURN_CHECKPOINT.value,
    )
    public = {key: value for key, value in outer.items() if key != "sealed"}
    return {**(content if isinstance(content, dict) else {}), **public}


class ConversationInbox:
    """One conversation's marker, inbox and waiting turns."""

    def __init__(self, tenant_id: str, conversation_id: str, *, client: Any = None) -> None:
        self.tenant_id = tenant_id
        self.conversation_id = conversation_id
        self._given = client

    # -- keys and scripts ----------------------------------------------------------------------------------------

    def _client(self) -> Any:
        if self._given is not None:
            return self._given
        from motet.core.distributed.redis_manager import get_portal_redis_client

        return get_portal_redis_client(_SERVICE)

    def _key(self, name: str) -> str:
        return tenant_key(self.tenant_id, _logical(self.conversation_id, name))

    def _run(self, script: str, args: Sequence[Any], *, loop_id: str = "", next_loop: str = "",
             work_id: str = "") -> Any:
        keys = [
            self._key("active_turn"), self._key("inbox"), self._key("waiting"), self._key("queue"),
            self._key("queue_held"), self._key("message_turns"), self._key("suspended_turns"),
            self._key("unanswered"), self._key(f"taken:{loop_id or 'none'}"), self._key(f"taken:{next_loop or 'none'}"),
            waiting_index_key(self.tenant_id), self._key(f"work:{work_id or loop_id or 'none'}"),
        ]
        return self._client().eval(script, len(keys), *keys, *args)

    def _opened(self, raw: Any) -> Optional[Read]:
        """A recorded read with its messages opened; None when nothing was read."""
        text = redis_text(raw) if raw else ""
        if not text:
            return None
        found = json.loads(text)
        return Read(float(found["at"]), tuple(open_entry(self.tenant_id, self.conversation_id, stored)
                                              for stored in found["entries"]), int(found["work_left"]))

    # -- the marker ----------------------------------------------------------------------------------------------

    def marker(self) -> Optional[Marker]:
        """The loop that runs in the conversation, or None."""
        raw = self._client().hgetall(self._key("active_turn")) or {}
        row = {redis_text(k): redis_text(v) for k, v in raw.items()}
        if not row.get("loop_id"):
            return None
        return Marker(loop_id=row["loop_id"], task_id=row.get("task_id", ""), state=row.get("state", RUNNING),
                      agent_id=row.get("agent_id", ""), surface_id=row.get("surface_id", ""),
                      since=float(row.get("since") or 0), confirmed=row.get("confirmed") == "1",
                      work=row.get("work", ""), wait=json.loads(row["wait"]) if row.get("wait") else None,
                      listed_in=row.get("listed_in", ""))

    def running(self) -> Optional[Marker]:
        """The loop that runs in the conversation; a marker whose task is gone is freed first."""
        marker = self.marker()
        if marker is not None and self.is_stale(marker):
            self.takeover(marker.loop_id, work_id=marker.work)
            return self.marker()
        return marker

    def is_stale(self, marker: Marker) -> bool:
        """True when the marker's task has ended or has no record: the task's status decides, not a clock."""
        from motet.core.distributed.task_control import get_live_task

        if marker.listed_in and self._listed_as_running(marker.listed_in):
            return False
        row = get_live_task(marker.task_id, tenant_id=self.tenant_id)
        now = time.time()
        if row is None:
            return marker.confirmed and now - marker.since > NO_RECORD_GRACE_SECONDS
        if row.get("ended_at") or self._root_failed(row):
            return True
        return row.get("status") == "cancelled" and now - float(row.get("updated_at") or now) > NO_RECORD_GRACE_SECONDS

    def _listed_as_running(self, listed_in: str) -> bool:
        """The parent's work record says this sub-agent runs; one whose worker was lost is failed there by the sweep."""
        parent, _, work_id = listed_in.rpartition(":")
        state = self._client().hget(tenant_key(self.tenant_id, _logical(parent, f"work:{work_id}")),
                                    f"state:{self.conversation_id}")
        return bool(state) and redis_text(state) == WORK_RUNNING

    def _root_failed(self, row: Dict[str, Any]) -> bool:
        """The task's root command has a stored outcome: a turn frees its marker first, so its worker was lost."""
        from motet.core.distributed.redis_command_data_manager import get_redis_command_data_manager

        root = str(row.get("root_command_id") or "")
        return bool(root) and get_redis_command_data_manager().has_command_wait_outcome(root, tenant_id=self.tenant_id)

    def takeover(self, loop_id: str, *, work_id: str = "") -> bool:
        """Free the marker of a loop that is gone, keeping what it never answered; False when it is not the holder."""
        taken = bool(int(self._run(inbox_scripts.TAKEOVER, [loop_id, MARKER_TTL_SECONDS], loop_id=loop_id,
                                    work_id=work_id) or 0))
        if taken:
            logger.warning("conversation_marker_taken_over", tenant_id=self.tenant_id,
                           conversation_id=self.conversation_id, loop_id=loop_id)
            self._log_queue()
        return taken

    # -- a person's message --------------------------------------------------------------------------------------

    def write(self, entry: Entry, *, loop_id: str, task_id: str, mode: str = "steer", agent_id: str = "",
              surface_id: str = "", from_queue: bool = False) -> Written:
        """Deliver a message. ``mode``: ``steer`` (the default), ``refuse`` (only start a turn), ``queue``, or
        ``running`` (only to the loop ``loop_id``, while it runs; ``idle`` when it does not).

        ``loop_id`` and ``task_id`` are the turn's when the message starts one (``started``: the caller
        dispatches it with that loop id). ``from_queue`` sends a message that waits in the queue; the turn it
        starts reads it as ``start_message``.
        """
        raw = self._run(inbox_scripts.WRITE, [mode, time.time(), loop_id, task_id, agent_id, surface_id, entry.message_id,
                                 entry.stored, ROUTE_CLAIM_SECONDS, MARKER_TTL_SECONDS, RECEIPT_TTL_SECONDS, QUEUE_MAX,
                                 self.conversation_id, QUEUE_TTL_SECONDS, "1" if from_queue else ""],
                        next_loop=loop_id)
        parts = [redis_text(part) for part in raw]
        wake = json.loads(parts[4]) if len(parts) > 4 and parts[4] else None
        wrote = Written(parts[0], parts[1], parts[2], int(parts[3]), wake) if len(parts) > 3 else Written(parts[0])
        if wrote.outcome == "queued" or (from_queue and wrote.outcome != "gone"):
            self._log_queue(entry.message_id)
        return wrote

    def turn_of(self, message_id: str) -> Optional[str]:
        """The task of the turn that reads (or read) a message; None while it still waits."""
        found = self._client().hget(self._key("message_turns"), message_id)
        return redis_text(found) if found else None

    # -- the loop that holds the marker --------------------------------------------------------------------------

    def claim(self, *, loop_id: str, task_id: str, agent_id: str = "", surface_id: str = "",
              wait: Optional[Dict[str, Any]] = None, suspension_id: str = "", listed_in: str = "") -> Claimed:
        """Take the marker for a turn. ``wait`` is what the release needs to start this turn when it cannot now.

        ``listed_in`` is the parent's work record that lists a sub-agent (``Marker.listed_in``).
        """
        payload = json.dumps({**wait, "loop_id": loop_id, "task_id": task_id, "agent_id": agent_id}) if wait else ""
        raw = self._run(inbox_scripts.CLAIM, [time.time(), loop_id, task_id, agent_id, surface_id, payload, self.conversation_id,
                                 MARKER_TTL_SECONDS, suspension_id, listed_in], loop_id=loop_id)
        fields = list(raw[3] or [])
        reads = {redis_text(name): self._opened(value) for name, value in zip(fields[::2], fields[1::2])}
        return Claimed(redis_text(raw[0]), redis_text(raw[1]), redis_text(raw[2]),
                       {name: read for name, read in reads.items() if read is not None})

    def start_message(self, loop_id: str) -> Optional[Dict[str, Any]]:
        """The message ``loop_id``'s turn was started with, while that loop holds the marker."""
        marker = self.marker()
        if marker is None or marker.loop_id != loop_id:
            return None
        read = self._opened(self._client().hget(self._key(f"taken:{loop_id}"), "start"))
        return read.entries[0] if read else None

    def take(self, loop_id: str, read: int, *, work_id: str = "") -> Optional[Read]:
        """Everything in the inbox, for the marker's holder; the same read again returns the same messages."""
        return self._opened(self._run(inbox_scripts.TAKE, [loop_id, read, MARKER_TTL_SECONDS, time.time()], loop_id=loop_id,
                                      work_id=work_id))

    def close(self, loop_id: str, read: int, mode: str = "open", *, work_id: str = "",
              wake: Optional[Dict[str, Any]] = None) -> Tuple[str, Optional[Read]]:
        """The loop ended: ``("closing", None)``, or ``("reopened", read)`` for a message that arrived in time.

        ``mode="leave"`` closes whatever the inbox holds (it starts the next turn); ``"drain"`` closes and
        returns what the loop never read, for the turn's row.

        A loop whose background work is still out does not close with ``open``: ``("working", None)``, and it asks
        again when something arrives (``wake`` names the slice to resume then), or ``("approval", None)`` when all of
        it waits for one. ``last`` is ``open`` for a loop with one step left, which waits for all of it.
        """
        raw = self._run(inbox_scripts.CLOSE, [loop_id, read, MARKER_TTL_SECONDS, time.time(), mode,
                                              json.dumps(wake) if wake else "", self.conversation_id],
                        loop_id=loop_id, work_id=work_id)
        return redis_text(raw[0]), self._opened(raw[1])

    def release(self, loop_id: str, *, held: str = "", keep_unanswered: bool = False, suspension_id: str = "",
                suspended_until: float = 0.0, work_id: str = "") -> Next:
        """The turn's row is stored: hand the marker to what comes next, or free the conversation.

        ``held`` names why the turn ended without a reply (its queued messages wait for the person).
        ``loop_id=""`` starts what waits in a free conversation (the sweep). ``Next.work_left`` is how much
        the loop had started in the background that is not done; a turn that ends forgets it.
        """
        next_loop, next_task = str(uuid.uuid4()), str(uuid.uuid4())
        raw = self._run(inbox_scripts.RELEASE, [time.time(), loop_id, "1" if keep_unanswered else "", held, suspension_id,
                                   suspended_until, next_loop, next_task, MARKER_TTL_SECONDS, RECEIPT_TTL_SECONDS,
                                   self.conversation_id], loop_id=loop_id, next_loop=next_loop, work_id=work_id)
        kind, loop, task, payload = (redis_text(part) for part in raw[:4])
        work_left = int(raw[4])
        self._log_queue(json.loads(payload)["message_id"] if kind == "message" else None, only_if_waiting=True)
        if kind == "message":
            return Next(kind, loop, task, open_entry(self.tenant_id, self.conversation_id, payload), work_left)
        return Next(kind, loop, task, json.loads(payload) if payload else None, work_left)

    def give_back(self, loop_id: str, reason: str) -> List[str]:
        """The turn ``loop_id`` could not be started: its messages go to the front of the queue, held for ``reason``."""
        ids = [redis_text(i) for i in self._run(inbox_scripts.GIVE_BACK, [loop_id, reason, time.time(), self.conversation_id,
                                                             QUEUE_TTL_SECONDS], loop_id=loop_id) or []]
        for message_id in ids:
            self._log_queue(message_id)
        return ids

    # -- what a loop started in the background -------------------------------------------------------------------

    def open_work(self, loop_id: str, work_id: str, items: Dict[str, Dict[str, Any]], *, kind: str,
                  limit: int) -> Tuple[str, str]:
        """Record what the running loop starts, all of one ``kind``.

        ``("ok", "")``, ``("lost", "")`` (the loop does not run here), ``("full", "")`` (``limit`` of the kind are
        out), ``("same", item)`` when ``item``, still out, has this one's ``same``, or ``("unread", item)`` when
        ``item`` has a result the loop has not read. An item whose result was read starts again.
        """
        args: List[Any] = [loop_id, work_id, MARKER_TTL_SECONDS, limit, kind]
        for item, about in items.items():
            args += [item, json.dumps({**about, "kind": kind})]
        raw = self._run(inbox_scripts.WORK_OPEN, args, loop_id=loop_id, work_id=work_id)
        outcome, item = redis_text(raw[0]), redis_text(raw[1])
        if outcome == "ok":
            self._log_work(work_id, list(items))
        return outcome, item

    def post_work(self, work_id: str, item: str, state: str, value: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """An item's new state, with its result (a sealed entry) or what else is known about it now.

        ``("posted", wake)`` when its loop reads it next, ``("kept", None)`` while that loop's turn waits,
        ``("resume", link)`` when the turn waited for this, ``("gone", None)`` when nothing waits for it any more.
        """
        raw = self._run(inbox_scripts.WORK_POST, [item, state, value, MARKER_TTL_SECONDS], work_id=work_id)
        outcome, payload = redis_text(raw[0]), redis_text(raw[1])
        if outcome != "gone":
            self._log_work(work_id, [item])
        return outcome, json.loads(payload) if payload else None

    def adopt_work(self, loop_id: str, work_id: str) -> int:
        """The loop that resumes a turn goes on with its background work; how many results it has to read."""
        found = int(self._run(inbox_scripts.WORK_ADOPT, [loop_id, work_id, MARKER_TTL_SECONDS], loop_id=loop_id,
                              work_id=work_id))
        self._log_work(work_id, [])
        return found

    def park_work(self, work_id: str, link: Dict[str, Any]) -> bool:
        """The turn waits for an approval of its background work; True when a result is there already."""
        ready = bool(int(self._run(inbox_scripts.WORK_PARK, [json.dumps(link)], work_id=work_id)))
        self._log_work(work_id, [])
        return ready

    def work(self, work_id: str) -> Dict[str, WorkItem]:
        """What a loop started in the background, by item."""
        raw = self._client().hgetall(self._key(f"work:{work_id}")) or {}
        row = {redis_text(k): redis_text(v) for k, v in raw.items()}
        return {name[6:]: WorkItem(state, json.loads(row.get(f"about:{name[6:]}") or "{}"))
                for name, state in row.items() if name.startswith("state:")}

    def _log_work(self, work_id: str, items: Sequence[str]) -> None:
        """Write a work record's changed fields to the tenant's change log, so a rebuilt Valkey still has them."""
        from motet.core.records import change_log

        names = ["loop", "parked", *(f"{part}:{item}" for item in items for part in ("state", "about", "result"))]
        client, logical = self._client(), _logical(self.conversation_id, f"work:{work_id}")
        values = client.hmget(tenant_key(self.tenant_id, logical), names)
        if values[0] is None:
            return
        pipe, expires = client.pipeline(), time.time() + MARKER_TTL_SECONDS
        for name, value in zip(names, values):
            if value is not None:
                change_log.put_field(pipe, self.tenant_id, logical, name, redis_text(value), family=CHANGE_FAMILY,
                                     expires_at=expires)
            elif name == "parked":
                change_log.delete(pipe, self.tenant_id, logical, family=CHANGE_FAMILY, member=name,
                                  kind=change_log.KIND_FIELD)
        pipe.execute()

    def suspended(self) -> List[str]:
        """The checkpoints of the turns that wait (for an approval or a client's tool) and have not expired."""
        stored = self._client().hgetall(self._key("suspended_turns")) or {}
        now = time.time()
        return [redis_text(k) for k, until in stored.items() if float(redis_text(until)) > now]

    # -- the queue -----------------------------------------------------------------------------------------------

    def queue(self) -> QueueState:
        """The queued messages in the order they run, opened."""
        pipe = self._client().pipeline(transaction=False)
        pipe.zrange(self._key("waiting"), 0, -1)
        pipe.hgetall(self._key("queue"))
        pipe.get(self._key("queue_held"))
        members, stored, held = pipe.execute()
        by_id = {redis_text(k): v for k, v in (stored or {}).items()}
        ids = [redis_text(m).partition(":")[2] for m in members or [] if redis_text(m).startswith("message:")]
        entries = [open_entry(self.tenant_id, self.conversation_id, by_id[mid]) for mid in ids if mid in by_id]
        return QueueState(entries=entries, held=redis_text(held) if held and entries else "")

    def edit(self, entry: Entry) -> bool:
        """Replace a queued message's content; False when it has started or was deleted."""
        changed = self._run(inbox_scripts.QUEUE_EDIT, [entry.message_id, entry.stored]) is not None
        if changed:
            self._log_queue(entry.message_id)
        return changed

    def remove(self, message_id: str) -> bool:
        """Take a message off the queue; False when it has started or was deleted."""
        removed = self._run(inbox_scripts.QUEUE_EDIT, [message_id, ""]) is not None
        if removed:
            self._log_queue(message_id)
        return removed

    def forget(self) -> None:
        """Delete everything the conversation holds here (the conversation is deleted)."""
        ids = [entry["message_id"] for entry in self.queue().entries]
        marker = self.marker()
        pipe = self._client().pipeline()
        if marker is not None and marker.work:
            pipe.delete(self._key(f"work:{marker.work}"))
        for name in ("active_turn", "inbox", "waiting", "queue", "queue_held", "message_turns", "suspended_turns",
                     "unanswered"):
            pipe.delete(self._key(name))
        pipe.srem(waiting_index_key(self.tenant_id), self.conversation_id)
        pipe.execute()
        for message_id in ids:
            self._log_queue(message_id)

    def _log_queue(self, message_id: Optional[str] = None, *, only_if_waiting: bool = False) -> None:
        """Write the queue's current state for ``message_id`` (and whether it is held) to the tenant's change log."""
        from motet.core.records import change_log

        if only_if_waiting and message_id is None:
            return
        client, member = self._client(), f"message:{message_id}"
        read = client.pipeline(transaction=False)
        read.zscore(self._key("waiting"), member)
        read.hget(self._key("queue"), message_id or "")
        read.get(self._key("queue_held"))
        score, stored, held = read.execute()
        waiting, queue = _logical(self.conversation_id, "waiting"), _logical(self.conversation_id, "queue")
        held_key, expires = _logical(self.conversation_id, "queue_held"), time.time() + QUEUE_TTL_SECONDS
        pipe = client.pipeline()
        if message_id and score is not None and stored is not None:
            change_log.put_field(pipe, self.tenant_id, queue, message_id, redis_text(stored), family=CHANGE_FAMILY,
                                 expires_at=expires)
            change_log.add_zmember(pipe, self.tenant_id, waiting, member, float(score), family=CHANGE_FAMILY,
                                   expires_at=expires)
            change_log.add_member(pipe, self.tenant_id, "conversation:waiting_index", self.conversation_id,
                                  family=CHANGE_FAMILY)
        elif message_id:
            change_log.delete(pipe, self.tenant_id, queue, family=CHANGE_FAMILY, member=message_id,
                              kind=change_log.KIND_FIELD)
            change_log.delete(pipe, self.tenant_id, waiting, family=CHANGE_FAMILY, member=member,
                              kind=change_log.KIND_ZMEMBER)
        if held:
            change_log.put_string(pipe, self.tenant_id, held_key, redis_text(held), family=CHANGE_FAMILY,
                                  expires_at=expires)
        else:
            change_log.delete(pipe, self.tenant_id, held_key, family=CHANGE_FAMILY, kind=change_log.KIND_STRING)
        pipe.execute()


__all__ = [
    "CLOSING", "Claimed", "ConversationInbox", "Entry", "MARKER_TTL_SECONDS", "Marker", "Next", "Owner", "QUEUE_MAX",
    "QueueState", "RUNNING", "Read", "SENDER_PARENT", "SENDER_PERSON", "SENDER_RUNTIME",
    "WORK_DONE", "WORK_RUNNING", "WORK_WAITING", "WorkItem", "Written", "new_entry", "new_message_id", "open_entry",
    "waiting_index_key",
]
