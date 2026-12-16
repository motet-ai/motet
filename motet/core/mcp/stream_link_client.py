"""
Motet - MCP stream link: the owner's end

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-17

Description:
    The worker's end of a stream link (``motet.core.mcp.stream_link``): it
    holds the link's key, sends the seat its ``spawn``, and sends MCP
    requests to the instance's request stream, reading each answer from the
    response stream by request id. The MCP server seat serves the other end
    itself (``motet.core.seat.mcp_stream_link``).

    Several workers may hold a link to the same seat. Each reads the
    response stream from where it stood when it sent, and takes only the
    entry that names its own request, so one worker never consumes
    another's answer.

    A link's state entry also says when the server last announced that its
    tools changed (``STATE_TOOLS_FIELD``). A worker reads it with the
    state, before each call on a link it kept, and is woken for every link
    it called lately by the event the seat appends after the mark
    (``keep_following``: one thread holds a blocking read on those links'
    event streams, ``StreamType.EVENTS``, which the seat's proxy also
    writes its starts, errors and health checks to), so the server's
    announcement reaches the worker when it is made, whether a call
    caused it or none did. When the entry names a moment this process has
    not acted on, the worker lists the server again off the call's path
    (``follow_tools_mark``, ``mcp.link_tool_view``).

Dependencies:
    - motet.core.mcp.stream_link: the link's key and the ``spawn`` message
    - motet.core.mcp.stream_encryption: seals and opens the link's entries
    - motet.core.distributed.redis_manager: the synchronous Valkey client

Usage:
    link = StreamLink(service_id="weather", instance_key="weather:acme", routing_prefix=seat_id,
                      secret=link_secret, tenant_id="acme")
    link.spawn(LinkSpawn(command="weather-mcp", env={"API_KEY": key}, revision=revision))
    result = link.request("tools/call", {"name": "forecast", "arguments": {"city": "Boston"}})

Notes:
    - Synchronous, for a worker's command body.
    - A JSON-RPC error answer raises ``StreamLinkError`` with the server's
      message; no answer within the timeout raises ``TimeoutError``.
    - ``StreamLink`` takes the seat's id and secret from its caller;
      resolving them through the platform's ensure is
      ``ensure_stream_link``, which also reads the server's credentials
      (``motet.core.mcp.credentials``) and sends them in the sealed
      ``spawn``. A server reached only by URL, with nothing for its seat
      to start, is refused (``in_seat_http_url``).
    - A kept link is also for one review of the install
      (``tool_review.review_digest``, read from the installed servers on
      their 5 s cache): when the organization changed the review, the
      next call sends a ``spawn`` again, the seat swaps its hold in
      place without restarting the server, and the server is listed
      again off the call, so its view follows the new review.
    - The ensure names the revision of the caller's entry the server is
      about to be started with, and the platform keeps it on the seat's
      record: its idle pass discards a seat whose token was replaced
      and that no call has reached since.
    - ``review_refusal`` is that review's answer to one call before a
      seat is asked: a tool the install does not offer is refused on the
      worker, with no credential read and no seat started.
    - One listing per link at a time, and at most one every
      ``TOOLS_REFRESH_MIN_SECONDS`` however often the server announces;
      a mark seen sooner is acted on when that interval ends. A listing
      that fails leaves the mark unacted and is tried again; after
      ``FOLLOW_MAX_FAILURES`` in a row the link waits for its next call.
    - The follower is one thread per process, started by the first call
      on a link and ended when no link was called for
      ``FOLLOW_IDLE_SECONDS``. Its blocking read lasts at most
      ``FOLLOW_BLOCK_SECONDS``, so a link called meanwhile joins within
      that time, and a worker about to be snapshotted waits that long for
      the thread to end. A link it cannot read is dropped until its next
      call.
    - What a server says about a running call (the seat's ``progress``
      and ``elicitation`` events) is read by the thread that waits for
      the call's answer: ``call_watch`` gives it a function to run each
      time that wait comes back empty. A progress report goes on the
      call's card; a question is put to the person, the call is waited
      for while it is open, and the answer goes back on the link
      (``StreamLink.answer``). The model is told neither.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Callable, Dict, List, Optional

import structlog

from motet.core.mcp.protocol import (
    STREAM_MAXLEN,
    MCPRequestMessage,
    StreamType,
    generate_stream_name,
    infer_scope_from_instance_key,
)
from motet.core.distributed.snapshot_state import register_snapshot_unsafe
from motet.core.mcp.stream_encryption import decode_mcp_stream_fields, encode_mcp_stream_fields
from motet.core.mcp.stream_link import (
    ANSWER_METHOD, EVENT_ASK, EVENT_CALL_FIELD, EVENT_ERROR, EVENT_KIND_FIELD, EVENT_PROGRESS, EVENTS_NOT_ABOUT_TOOLS, EVENTS_SERVING_AGAIN, READER_SILENT_SECONDS, SPAWN_METHOD, STATE_OPEN, STATE_STALE_SECONDS, STATE_TOOLS_FIELD,
    LinkSpawn, derive_link_key, hold_link_key, link_group, progress_line,
)
from motet.core.utils.redis_decode import normalize_redis_mapping, redis_text, stream_field_text

logger = structlog.get_logger(__name__)

SPAWN_TIMEOUT_SECONDS = 240
CALL_TIMEOUT_SECONDS = 60
# A worker lists one link's server again at most this often, however often the server says its tools changed.
TOOLS_REFRESH_MIN_SECONDS = 3.0
# How long the seat has to take a person's answer to its server's question.
ANSWER_TIMEOUT_SECONDS = 15
# The most events one look for a running call's progress takes.
PROGRESS_READ_COUNT = 50
# How long a worker's follower waits, in one blocking read, for the seats of the links it used lately to append
# an event: a seat's write ends the wait at once, and a link called meanwhile joins at the next one.
FOLLOW_BLOCK_SECONDS = 0.5
# A link whose listing failed this many times in a row is no longer followed until its next call.
FOLLOW_MAX_FAILURES = 3
# The most event streams one blocking read names.
FOLLOW_MAX_STREAMS = 512
# A link this worker has not called for this long is no longer read: its next call reads the mark itself.
FOLLOW_IDLE_SECONDS = 600.0


class StreamLinkError(RuntimeError):
    """The seat or its server answered a link request with an error."""


class StreamLink:
    """One worker's hold on one MCP server seat's stream link."""

    def __init__(self, *, service_id: str, instance_key: str, routing_prefix: str, secret: str,
                 tenant_id: str, project_id: str = "default", redis_client: Any = None) -> None:
        self.service_id = service_id
        self.instance_key = instance_key
        self.routing_prefix = routing_prefix
        self.tenant_id = tenant_id
        self.project_id = project_id
        self._redis = redis_client
        hold_link_key(routing_prefix, derive_link_key(secret, instance_key))
        visibility, _lifecycle = infer_scope_from_instance_key(service_id, instance_key)

        def _stream(stream_type: StreamType) -> str:
            return generate_stream_name(service_id, visibility, instance_key, stream_type,
                                        routing_prefix=routing_prefix, bus_tenant_id=tenant_id)

        self.state_stream = _stream(StreamType.STATE)
        # The seat's serving life this link was spawned in (the spawn's answer names it).
        self.life = ""
        # When the server last said its tools changed, as the seat's state entry (or its spawn's answer) names it.
        self.tools_marker = ""
        # The seat's events about this instance (its proxy's: started, error, tools_changed, ...), and the id of
        # the newest one this link has seen: where a blocking read for the next one starts.
        self.events_stream = _stream(StreamType.EVENTS)
        self.event_cursor = ""
        self.link_stream = _stream(StreamType.LINK)
        self.request_stream = _stream(StreamType.REQUESTS)
        self.response_stream = _stream(StreamType.RESPONSES)

    def _client(self) -> Any:
        # Resolved at each use: a worker restored from a snapshot has other Valkey credentials than
        # the life that made this link, and a client kept here would still sign in with the old ones.
        if self._redis is not None:
            return self._redis
        # Portal-aware: inside a command (a tool call's ensure, its watch, an answer) each operation, a
        # blocking read included, awaits the worker's loop and stalls no other command; the follower's own
        # thread and the API, with no portal, get the sync client.
        from motet.core.distributed.redis_manager import get_portal_redis_client

        return get_portal_redis_client(f"mcp_stream_link_{self.routing_prefix}")

    def spawn(self, spawn: LinkSpawn, *, timeout_seconds: int = SPAWN_TIMEOUT_SECONDS) -> Dict[str, Any]:
        """Have the seat start its server (or confirm the one it runs): ``{"ready", "already", "pid", "revision", "life"}``."""
        ready = self._send(self.link_stream, StreamType.LINK, SPAWN_METHOD, spawn.model_dump(mode="json"),
                           timeout_seconds=timeout_seconds)
        self.life = str(ready.get("life") or "")
        self.tools_marker = str(ready.get(STATE_TOOLS_FIELD) or "")
        return ready

    def is_open(self) -> bool:
        """Whether the life this link was spawned in still reads its streams (the state stream's entry).

        False once the seat paused for a snapshot or serves another life
        (its key is another), or when the seat has gone silent: its reader
        last asked Valkey for the link's entries too long ago, or, where
        the readers cannot be read, its entry is older than a serving seat
        lets it get (on Valkey's own clock). The owner then ensures the
        seat again.
        """
        if not self.life:
            return False
        pipe = self._client().pipeline(transaction=False)
        pipe.xrevrange(self.state_stream, count=1)
        pipe.time()
        pipe.xinfo_consumers(self.link_stream, link_group(self.service_id, self.instance_key))
        newest, clock, readers = pipe.execute(raise_on_error=False)
        if isinstance(newest, Exception):
            raise newest
        if not newest:
            return False
        entry_id = newest[0][0]
        if self._serving_entry(newest[0][1]) is None:
            return False
        silent_ms = _least_idle_ms(readers)
        if silent_ms is not None:
            # The seat's own reader: it asks about once a second while it serves.
            return silent_ms < READER_SILENT_SECONDS * 1000
        if isinstance(clock, Exception):
            raise clock
        seconds, micros = clock
        written_ms = int(redis_text(entry_id).split("-")[0])
        return (int(seconds) * 1000 + int(micros) // 1000) - written_ms < STATE_STALE_SECONDS * 1000

    def read_tools_marker(self) -> Optional[str]:
        """The tools mark the seat's state entry names now ("" for none), or None when this life no longer serves.

        One read of the state stream's entry. The link's own ``tools_marker`` follows it.
        """
        if not self.life:
            return None
        newest = self._client().xrevrange(self.state_stream, count=1)
        if not newest or self._serving_entry(newest[0][1]) is None:
            return None
        return self.tools_marker

    def _serving_entry(self, raw: Any) -> Optional[Dict[str, Any]]:
        """The state stream's entry when it says this life serves (``tools_marker`` then follows it), else None."""
        entry = normalize_redis_mapping(raw)
        if str(entry.get("life") or "") != self.life or str(entry.get("state") or "") != STATE_OPEN:
            return None
        self.tools_marker = str(entry.get(STATE_TOOLS_FIELD) or "")
        return entry

    def start_event_cursor(self) -> str:
        """Point ``event_cursor`` at the newest event the seat has written (``0-0`` when it wrote none) and return it.

        Read before the state entry: an event the seat writes after this is one a blocking read from the cursor
        returns, so nothing between the two reads is missed.
        """
        self.event_cursor = _newest_id(self._client(), self.events_stream)
        return self.event_cursor

    def open_event(self, raw: Any) -> Dict[str, Any]:
        """One event entry of this link's event stream, opened: ``{"event_type", "event_data", ...}``.

        ``{}`` for an entry that does not open (another life's, or a damaged
        one): that is logged where it failed.
        """
        from motet.core.security.record_errors import RecordUnreadable

        entry = normalize_redis_mapping(raw)
        try:
            return _open_entry(self.events_stream, entry, str(entry.get("request_id") or ""))
        except (RecordUnreadable, ValueError):
            return {}

    def call_events(self, request_id: str, cursor: str) -> "tuple[str, List[tuple[str, Dict[str, Any]]]]":
        """The seat's events about one running call after ``cursor`` (``(kind, data)``, oldest first) and the cursor
        to pass next: its progress reports and the questions its server asks the person.

        One read that does not wait. A call starts from the id its request
        was written under: both streams are in one Valkey, so every event
        about the call has a later id. An event that does not open is
        skipped: these are views of the call, never its answer.
        """
        batches = self._client().xread({self.events_stream: cursor or "0-0"}, count=PROGRESS_READ_COUNT)
        found: List[tuple[str, Dict[str, Any]]] = []
        for entry_id, raw in [e for _name, entries in batches or [] for e in entries]:
            cursor = redis_text(entry_id)
            if _event_kind(raw) not in ("", EVENT_PROGRESS, EVENT_ASK):
                continue
            if stream_field_text(raw, EVENT_CALL_FIELD) not in ("", request_id):
                continue  # another call's event on a shared instance: never opened here
            data = self.open_event(raw)
            event_data = data.get("event_data") or {}
            kind = str(data.get("event_type") or "")
            if kind in (EVENT_PROGRESS, EVENT_ASK) and str(event_data.get("request_id") or "") == request_id:
                found.append((kind, event_data))
        return cursor or "0-0", found

    def answer(self, ask_id: str, action: str, content: Optional[Dict[str, Any]] = None) -> bool:
        """Send the person's answer to a question the seat's server asked; False when the seat no longer waits."""
        told = self._send(self.link_stream, StreamType.LINK, ANSWER_METHOD,
                          {"ask_id": ask_id, "action": action, "content": content or {}},
                          timeout_seconds=ANSWER_TIMEOUT_SECONDS)
        return bool(told.get("delivered"))

    def request(self, method: str, params: Optional[Dict[str, Any]] = None, *,
                timeout_seconds: int = CALL_TIMEOUT_SECONDS, principal_id: Optional[str] = None,
                entry_revision: Optional[str] = None) -> Dict[str, Any]:
        """Send one MCP request to the server and return its JSON-RPC result."""
        return self._send(self.request_stream, StreamType.REQUESTS, method, params or {},
                          timeout_seconds=timeout_seconds, principal_id=principal_id, entry_revision=entry_revision)

    def reads(self) -> bool:
        """Whether the seat asked Valkey for its link's entries lately: False for a seat that stopped without a word."""
        silent_ms = _least_idle_ms(self._readers(self._client()))
        return silent_ms is not None and silent_ms <= READER_SILENT_SECONDS * 1000

    def _readers(self, client: Any) -> Any:
        """The link group's readers as Valkey reports them, or the error it answered with."""
        try:
            return client.xinfo_consumers(self.link_stream, link_group(self.service_id, self.instance_key))
        except Exception as exc:  # no group yet, or a refusal: the caller reads either as nobody reading
            logger.warning("mcp_stream_link_readers_unreadable", service_id=self.service_id, error=str(exc),
                           error_type=type(exc).__name__)
            return exc

    def _send(self, stream: str, stream_type: StreamType, method: str, params: Dict[str, Any], *,
              timeout_seconds: int, principal_id: Optional[str] = None,
              entry_revision: Optional[str] = None) -> Dict[str, Any]:
        client = self._client()
        request_id = str(uuid.uuid4())
        message = MCPRequestMessage(
            id=request_id, stream_type=stream_type, service_id=self.service_id, instance_key=self.instance_key,
            worker_id=self.routing_prefix, timeout_ms=timeout_seconds * 1000, principal_id=principal_id,
            tenant_id=self.tenant_id, project_id=self.project_id, entry_revision=entry_revision,
            jsonrpc_request={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
        )
        fields = encode_mcp_stream_fields(stream_name=stream, message=message, tenant_id=self.tenant_id,
                                          project_id=self.project_id, message_type=stream_type.value)
        # Where the response stream stands before the request goes: the answer is after it.
        cursor = _newest_id(client, self.response_stream)
        client.xadd(stream, fields, maxlen=STREAM_MAXLEN.get(stream_type, 1000), approximate=True)
        deadline = time.monotonic() + timeout_seconds
        sent_at = time.monotonic()
        while time.monotonic() < deadline:
            if stream_type == StreamType.LINK and time.monotonic() - sent_at > READER_SILENT_SECONDS:
                # Nobody reads the link: the seat is gone or never opened it. Waiting longer changes nothing.
                if not self.reads():
                    raise StreamLinkError(f"{self.service_id}: its seat does not read its stream link "
                                          f"(no answer to {method} after {time.monotonic() - sent_at:.0f}s)")
            block_ms = max(1, min(1000, int((deadline - time.monotonic()) * 1000)))
            batches = client.xread({self.response_stream: cursor}, count=20, block=block_ms)
            for _stream_name, entries in batches or []:
                for entry_id, raw in entries:
                    cursor = redis_text(entry_id)
                    entry = normalize_redis_mapping(raw)
                    if str(entry.get("request_id") or "") != request_id:
                        continue
                    data = _open_entry(self.response_stream, entry, request_id)
                    answer = data.get("jsonrpc_response") or {}
                    if "error" in answer:
                        error = answer.get("error") or {}
                        raise StreamLinkError(str(error.get("message") or error))
                    return dict(answer.get("result") or {})
        raise TimeoutError(f"{self.service_id}: no answer to {method} over its stream link within {timeout_seconds}s")


def call_watch(link: StreamLink, request_id: str, since: str) -> Optional[Callable[[], float]]:
    """What the thread that waits for one call's answer does each time a second passes with none.

    The function it returns reads the seat's events about the call since
    ``since`` (the id the call's request was written under): a progress
    report goes on the call's card (``tool_output`` frames, stream
    ``progress``), and a question the server asks is put to the person
    (``motet.core.mcp.asks``) or declined for them, and answered over the
    link once they answer. It returns the Unix time until which the call
    must be waited for whatever its own limit (0.0 for none): a question
    that is open. Its ``notes`` are what Motet adds to the call's result
    when a question was declined for the person or nobody answered in time
    (the server only says it got no answer). None outside a tool call with a card: nothing is read,
    and the seat answers a question it could hand to nobody by itself. A
    look that fails is logged and the wait goes on.
    """
    from motet.core.commands.context import get_motet_context_optional
    from motet.core.mcp import asks
    from motet.core.tools.tool_output import _RUNNING, tool_output_sink

    sink, call, motet = tool_output_sink(), _RUNNING.get(), get_motet_context_optional()
    if sink is None or call is None or motet is None:
        return None
    cursor = since
    open_asks: Dict[str, Any] = {}
    notes: List[str] = []  # what Motet adds to the call's result about a question nobody was shown or answered

    def _ask(event: Dict[str, Any]) -> None:
        ask_id = str(event.get("ask_id") or "")
        why_not = asks.cannot_ask(motet, link.service_id)
        if why_not:
            logger.info("mcp_server_question_declined", service_id=link.service_id, reason=why_not)
            link.answer(ask_id, "decline")
            notes.append(asks.declined_note(why_not))
            return
        open_asks[ask_id] = asks.open_ask(motet, call, server_id=link.service_id, event=event)

    def _settle() -> None:
        for ask_id, ask in list(open_asks.items()):
            told = asks.answered(ask)
            if told is not None:
                link.answer(ask_id, told["action"], told.get("content"))
            elif ask.expires_at > time.time():
                continue
            else:
                notes.append(asks.UNANSWERED_NOTE)
            del open_asks[ask_id]
            asks.close(motet, call, ask, told["action"] if told is not None else "cancel")

    def _look() -> float:
        nonlocal cursor
        try:
            cursor, events = link.call_events(request_id, cursor)
            for kind, event in events:
                if kind == EVENT_PROGRESS:
                    line = progress_line(event)
                    if line:
                        sink("progress", line)
                else:
                    _ask(event)
            _settle()
        except Exception as exc:
            logger.warning("mcp_call_watch_failed", service_id=link.service_id, error=str(exc),
                           error_type=type(exc).__name__, exc_info=True)
        return max((ask.expires_at for ask in open_asks.values()), default=0.0)

    def _done() -> None:
        # The call ended (answered, failed or timed out): a question still open has nobody to answer it.
        for ask in open_asks.values():
            asks.close(motet, call, ask, "cancel")
        open_asks.clear()

    _look.done = _done  # type: ignore[attr-defined]
    _look.notes = notes  # type: ignore[attr-defined]
    return _look


def _least_idle_ms(readers: Any) -> Optional[int]:
    """How long ago the most recent reader of a group asked, from ``XINFO CONSUMERS``; None when it cannot be told."""
    if isinstance(readers, Exception) or not readers:
        return None
    idle: List[int] = []
    for reader in readers:
        fields = {(k.decode() if isinstance(k, bytes) else str(k)): v for k, v in dict(reader).items()}
        try:
            idle.append(int(fields["idle"]))
        except (KeyError, TypeError, ValueError):
            continue
    return min(idle) if idle else None


# (tenant, instance key) -> (the link this process holds, the revision it was spawned for, its token's expiry,
# the digest of the review it was spawned with).
_links: Dict[Any, Any] = {}
# (tenant, server) -> (the installed entry last read, its review, the review's digest): one digest per read of
# the installed servers, not one per call.
_reviews: Dict[Any, Any] = {}


def _review_of(tenant_id: str, service_id: str, entry: Dict[str, Any]) -> "tuple[Optional[Dict[str, Any]], str]":
    """The install's review (``x-review``) and its digest, computed once per entry the installed servers answer."""
    from motet.core.mcp.tool_review import review_digest, review_for_installed

    known = _reviews.get((tenant_id, service_id))
    if known is not None and known[0] is entry:
        return known[1], known[2]
    review = review_for_installed(entry)
    digest = review_digest(review)
    _reviews[(tenant_id, service_id)] = (entry, review, digest)
    return review, digest


def review_refusal(tenant_id: str, service_id: str, tool_name: str) -> Optional[str]:
    """Why the install's review refuses a call of ``tool_name``, or None: known here, before any seat is asked.

    What the review says on its own: a tool it does not offer, or one it turned off. The seat's hold refuses
    the same calls, and also a reviewed tool whose listed parameters changed, which only the seat knows. None
    for a server that is not held to a review, and for one that is not installed (the call's path answers that).
    """
    from motet.core.bundles.mcp_installs import installed_mcp_service
    from motet.core.mcp.tool_review import ToolHold

    entry = installed_mcp_service(tenant_id, service_id)
    if entry is None:
        return None
    hold = ToolHold.of(_review_of(tenant_id, service_id, entry)[0])
    return hold.call_refusal(tool_name) if hold is not None else None


# (tenant, instance key) -> the tools mark this process last acted on, and when it last began a listing for one.
_tools_acted: Dict[Any, str] = {}
_tools_listing: Dict[Any, float] = {}
_tools_busy: "set[Any]" = set()
# (tenant, instance key) -> how many listings in a row failed.
_tools_failures: Dict[Any, int] = {}
_tools_lock: Any = None


def _tools_guard() -> Any:
    global _tools_lock
    if _tools_lock is None:
        from motet.core.workers.concurrency_primitives import WorkerLock

        _tools_lock = WorkerLock()
    return _tools_lock


def follow_tools_mark(link: StreamLink, entry: Dict[str, Any], config: Dict[str, Any], *,
                      principal_id: Optional[str], started: bool) -> bool:
    """List the link's server again when it started or said its tools changed; True when a listing began.

    ``started`` is a server this worker's ``spawn`` just started: it is listed once. Otherwise the link's
    ``tools_marker`` (the seat's state entry) is compared with the mark this process last acted on for the
    instance. The listing runs on a thread of its own (``link_tool_view.refresh_in_background``), never on the
    call; the mark counts as acted on once the listing succeeds.
    """
    from motet.core.mcp.link_tool_view import refresh_in_background
    from motet.core.mcp.tool_review import review_for_installed

    key = (link.tenant_id, link.instance_key)
    marker = link.tools_marker
    with _tools_guard():
        if not started:
            if not marker or marker == _tools_acted.get(key, ""):
                return False
            if key in _tools_busy or time.monotonic() - _tools_listing.get(key, float("-inf")) < TOOLS_REFRESH_MIN_SECONDS:
                return False  # a later call acts on it
        elif key in _tools_busy:
            return False
        _tools_busy.add(key)
        _tools_listing[key] = time.monotonic()

    def _done(succeeded: bool) -> None:
        with _tools_guard():
            _tools_busy.discard(key)
            if succeeded:
                _tools_acted[key] = marker
                _tools_failures.pop(key, None)
            else:
                _tools_failures[key] = _tools_failures.get(key, 0) + 1

    if not started:
        logger.info("mcp_stream_link_tools_mark_seen", service_id=link.service_id, instance_key=link.instance_key,
                    marker=marker)
    try:
        refresh_in_background(link, link.service_id, config, tenant_id=link.tenant_id, principal_id=principal_id,
                              baseline=list(entry.get("tools") or []), review=review_for_installed(entry),
                              on_done=_done, project_id=link.project_id)
    except Exception:
        _done(False)
        raise
    return True


# (tenant, instance key) -> (the person the link's server runs as, when this worker last called it): the links
# whose seats' events this process waits on between calls.
_followed: Dict[Any, Any] = {}
_follower: Any = None


def keep_following(key: Any, principal_id: Optional[str]) -> None:
    """Have this process hear the link's server say its tools changed, from now on (a call just used the link).

    A server announces a change when it happens: after it answers the call that caused it, or with no call at
    all. Its seat writes the moment into the link's state entry and then appends a ``tools_changed`` event, and
    one thread per process waits for events in a blocking read over the event streams of every link the
    process called in the last ``FOLLOW_IDLE_SECONDS``, so the seat's write itself wakes the worker. The thread
    ends when no link is followed.
    """
    global _follower
    from motet.core.workers.concurrency_primitives import WorkerThread

    with _tools_guard():
        _followed[key] = (principal_id, time.monotonic())
        if _follower is None or not _follower.is_alive():
            _follower = WorkerThread(target=_follow_links, daemon=True)
            _follower.start()


def _follow_links() -> None:
    """The follower thread: wait for followed links' seats to append events and list a server whose tools mark is new.

    Each turn reads the state entry of every link that is new to the thread, whose seat just appended an
    event, or whose mark is not acted on yet (a listing under way, or one held back by
    ``TOOLS_REFRESH_MIN_SECONDS``); then waits up to ``FOLLOW_BLOCK_SECONDS`` for the next event.
    """
    global _follower

    due: "set[Any]" = set()    # links to read this turn
    known: "set[Any]" = set()  # links whose entry this thread has read
    while True:
        with _tools_guard():
            now = time.monotonic()
            for key in [k for k, (_who, used) in _followed.items() if now - used > FOLLOW_IDLE_SECONDS]:
                _followed.pop(key, None)
            targets = dict(_followed)
            if not targets:
                _follower = None
                return
        known &= set(targets)
        due = (due & set(targets)) | (set(targets) - known)
        pending: "set[Any]" = set()
        for key in due:
            if key not in known and not _start_events(key):
                continue
            known.add(key)
            if _follow_once(key, targets[key][0]):
                pending.add(key)
        with _tools_guard():
            waiting = [key for key in targets if key in _followed]
        due = pending | _wait_for_events(waiting)


def _start_events(key: Any) -> bool:
    """Point a newly followed link at the newest event its seat wrote; False when it cannot be read (unfollowed)."""
    held = _links.get(key)
    if held is None:
        with _tools_guard():
            _followed.pop(key, None)
        return False
    try:
        held[0].start_event_cursor()
        return True
    except Exception as exc:
        with _tools_guard():
            _followed.pop(key, None)
        logger.warning("mcp_stream_link_tools_follow_failed", service_id=held[0].service_id,
                       instance_key=held[0].instance_key, error=str(exc), error_type=type(exc).__name__,
                       exc_info=True, note="not followed until its next call")
        return False


def _wait_for_events(keys: List[Any]) -> "set[Any]":
    """Block until a seat of ``keys``' links appends an event, at most ``FOLLOW_BLOCK_SECONDS``; whose did.

    One blocking read per tenant over its links' event streams, each from the newest event this process has
    seen (the link's ``event_cursor``, moved past what the read returns). The events are not opened here: an
    event has its link's state entry read again unless its plain kind says it is not about the server's tools
    (``EVENTS_NOT_ABOUT_TOOLS``: a call's progress, a health check), and a ``tools_changed`` is written after
    the mark it announces. A read that fails stops following that tenant's links until their next call (warning
    ``mcp_stream_link_tools_follow_failed``).
    """
    from motet.core.workers.concurrency_primitives import worker_sleep

    by_tenant: Dict[str, Dict[str, Any]] = {}
    for key in keys:
        held = _links.get(key)
        if held is None or not held[0].event_cursor:
            continue
        by_tenant.setdefault(str(held[0].tenant_id), {})[held[0].events_stream] = key
    if not by_tenant:
        worker_sleep(FOLLOW_BLOCK_SECONDS)
        return set()
    wrote: "set[Any]" = set()
    block_ms = max(1, int(FOLLOW_BLOCK_SECONDS * 1000 / len(by_tenant)))
    for tenant_id, streams in by_tenant.items():
        names = list(streams)[:FOLLOW_MAX_STREAMS]
        try:
            links = {name: _links[streams[name]][0] for name in names if streams[name] in _links}
            if not links:
                continue
            cursors = {name: link.event_cursor for name, link in links.items()}
            batches = next(iter(links.values()))._client().xread(cursors, count=20, block=block_ms)
        except Exception as exc:
            with _tools_guard():
                for key in streams.values():
                    _followed.pop(key, None)
            logger.warning("mcp_stream_link_tools_follow_failed", tenant_id=tenant_id, links=len(streams),
                           error=str(exc), error_type=type(exc).__name__, exc_info=True,
                           note="not followed until their next call")
            continue
        for stream_name, entries in batches or []:
            name = redis_text(stream_name)
            if not entries or name not in links:
                continue
            links[name].event_cursor = redis_text(entries[-1][0])
            _note_serving(links[name], entries)
            if any(_event_kind(raw) not in EVENTS_NOT_ABOUT_TOOLS for _entry_id, raw in entries):
                wrote.add(streams[name])
    return wrote


def _note_serving(link: StreamLink, entries: Any) -> None:
    """Keep the organization's record of servers that do not serve in step with a seat's events.

    An ``error`` event (the server did not start, or stopped and was not
    restarted) is recorded with its reason; ``started`` and ``restarted``
    clear the instance's record. Neither write raises.
    """
    from motet.core.mcp.start_failures import clear_failed_start, record_failed_start

    for _entry_id, raw in entries:
        kind = _event_kind(raw)
        if kind == EVENT_ERROR:
            told = (link.open_event(raw).get("event_data") or {}).get("error")
            record_failed_start(link.tenant_id, link.service_id, link.instance_key,
                                told or "the server stopped")
        elif kind in EVENTS_SERVING_AGAIN:
            clear_failed_start(link.tenant_id, link.service_id, link.instance_key)


def _event_kind(raw: Any) -> str:
    """An event entry's plain kind ("" when it names none: such an event is taken to be about anything)."""
    return stream_field_text(raw, EVENT_KIND_FIELD)


def _newest_id(client: Any, stream: str) -> str:
    """The id of a stream's newest entry (``0-0`` when it has none)."""
    newest = client.xrevrange(stream, count=1)
    return redis_text(newest[0][0]) if newest else "0-0"


def _open_entry(stream_name: str, entry: Dict[str, Any], request_id: str) -> Dict[str, Any]:
    """One normalized entry of a link's stream, opened; raises what ``decode_mcp_stream_fields`` raises."""
    opened: Dict[str, Any] = decode_mcp_stream_fields(
        stream_name=stream_name, envelope_json=str(entry.get("_envelope") or ""),
        message_type=str(entry.get("message_type") or ""), request_id=request_id,
        tenant_id=str(entry.get("tenant_id") or ""), project_id=str(entry.get("project_id") or ""),
        service_id=str(entry.get("service_id") or ""),
    )
    return opened


def _follow_once(key: Any, principal_id: Optional[str]) -> bool:
    """Read one followed link's state entry and list its server when the mark is one this process has not acted
    on; True while the mark is still unacted (a listing under way or held back), so the next turn reads again.

    A link that is gone, or one whose entry cannot be read, is no longer followed: its next call follows it again.
    """
    from motet.core.bundles.mcp_installs import installed_mcp_service
    from motet.core.mcp.server_config import normalize_server_config_dict

    held = _links.get(key)
    if held is None:
        with _tools_guard():
            _followed.pop(key, None)
        return False
    link = held[0]
    try:
        marker = link.read_tools_marker()
        if marker is None:
            with _tools_guard():
                _followed.pop(key, None)  # another life, or closed: the next call ensures the link again
            return False
        with _tools_guard():
            if not marker or marker == _tools_acted.get(key, ""):
                return False
            if _tools_failures.get(key, 0) >= FOLLOW_MAX_FAILURES:
                # Its listing keeps failing: the next call on the link tries again.
                _tools_failures.pop(key, None)
                _followed.pop(key, None)
                return False
        entry = installed_mcp_service(link.tenant_id, link.service_id)
        if entry is None:
            with _tools_guard():
                _followed.pop(key, None)
            return False
        config = normalize_server_config_dict(link.service_id, dict(entry.get("config") or {}))
        follow_tools_mark(link, entry, config, principal_id=principal_id, started=False)
        return True
    except Exception as exc:
        with _tools_guard():
            _followed.pop(key, None)
        logger.warning("mcp_stream_link_tools_follow_failed", service_id=link.service_id,
                       instance_key=link.instance_key, error=str(exc), error_type=type(exc).__name__, exc_info=True,
                       note="not followed until its next call")
        return False


def _drop_links_for_snapshot() -> bool:
    """Before a snapshot of this worker: its links and their keys go; the next life ensures each again."""
    from motet.core.mcp.stream_link import forget_link_key

    held = list(_links.values())
    _links.clear()
    _reviews.clear()
    with _tools_guard():
        _tools_acted.clear()
        _tools_listing.clear()
        _tools_failures.clear()
        _followed.clear()
        follower = _follower
    if follower is not None:
        # Its blocking read ends within FOLLOW_BLOCK_SECONDS and it then finds nothing to follow: a snapshot
        # never holds a read that waits on the seat.
        follower.join(FOLLOW_BLOCK_SECONDS + 0.5)
    for kept in held:
        forget_link_key(kept[0].routing_prefix)
    return bool(held)


register_snapshot_unsafe("mcp_stream_links", _drop_links_for_snapshot)


def _resolved_env(env: Dict[str, Any]) -> Dict[str, str]:
    """A server's ``env`` with each ``${VAR}`` read from this process's environment ("" when it is unset)."""
    import os
    import re

    def _value(raw: Any) -> str:
        return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda match: os.environ.get(match.group(1), ""), str(raw))

    return {str(name): _value(value) for name, value in (env or {}).items()}


def _log_key() -> Optional[Dict[str, str]]:
    """This worker's data key for the seat's output lines, when it has one (a worker seat does)."""
    try:
        from motet.core.seat import tenant_log

        key = tenant_log.handoff()
    except Exception as exc:
        logger.warning("mcp_stream_link_log_key_unavailable", error=str(exc), error_type=type(exc).__name__,
                       exc_info=True)
        return None
    return dict(key) if key else None


def in_seat_http_url(service_id: str, config: Dict[str, Any]) -> str:
    """The URL an HTTP server listens on inside its seat; "" for a stdio server.

    A stream link carries a server that runs in its seat: a stdio one, or
    an HTTP one the seat starts (``start_server``, with its ``command`` and
    the ``base_url`` it listens on). An HTTP server that is only a URL
    runs in no seat and is refused; a remote server is a ``transport:
    remote`` package, whose seat runs the bridge as a stdio child.
    """
    transport = str(config.get("transport") or "stdio")
    if transport == "stdio":
        return ""
    url = str(config.get("base_url") or "")
    if transport != "http" or not config.get("start_server") or not config.get("command") or not url:
        raise StreamLinkError(f"{service_id}: a stream link carries a server that runs in its seat (stdio, or an "
                              f"HTTP server the seat starts); this one is {transport} with no server to start")
    return url


def forget_stream_link(tenant_id: str, instance_key: str) -> None:
    """Let go of a link whose seat may be gone: the next call ensures it again."""
    _links.pop((tenant_id, instance_key), None)


def _server_environment(service_id: str, config: Dict[str, Any], *, tenant_id: str, project_id: str,
                        principal_id: Optional[str], conversation_id: Optional[str],
                        task_id: Optional[str]) -> "tuple[Dict[str, str], Optional[str]]":
    """The server's environment for this caller, credentials included, and when its token expires.

    Read by ``credentials.instance_environment``: the caller's own lockbox
    entry for a server that acts as each caller, the scope's credential for
    a shared one. A server with no ``auth`` gets its configured ``env`` and
    no vault read.
    """
    if not config.get("auth"):
        return _resolved_env(config.get("env") or {}), None
    from motet.core.commands.base import CommandContext
    from motet.core.mcp.server_config import MCPInstanceConfig
    from motet.core.mcp.credentials import credential_context, instance_environment
    from motet.core.mcp.protocol import Visibility
    from motet.core.utils.async_helpers import run_async_safe

    service_config = MCPInstanceConfig(**config)
    caller = CommandContext(task_id=task_id or "credential_lookup", principal_id=principal_id or "",
                            tenant_id=tenant_id, project_id=project_id, conversation_id=conversation_id or "")
    ctx = credential_context(service_config.visibility, tenant_id=tenant_id, principal_id=principal_id,
                             project_id=project_id,
                             command_context=caller if service_config.visibility == Visibility.USER else None)
    env, expires_at = run_async_safe(instance_environment(service_id, service_config, ctx))
    return {str(name): str(value) for name, value in env.items()}, expires_at


def _follow_quietly(link: StreamLink, entry: Dict[str, Any], config: Dict[str, Any], *,
                    principal_id: Optional[str], started: bool) -> None:
    """``follow_tools_mark`` for a call's path: a listing that cannot begin never fails the call."""
    try:
        follow_tools_mark(link, entry, config, principal_id=principal_id, started=started)
    except Exception as exc:
        logger.warning("mcp_stream_link_tools_follow_failed", service_id=link.service_id,
                       instance_key=link.instance_key, error=str(exc), error_type=type(exc).__name__, exc_info=True)


def _token_due(expires_at: Optional[str]) -> bool:
    if not expires_at:
        return False
    from motet.core.security.oauth_manager import token_due

    return bool(token_due(expires_at))


def ensure_stream_link(*, service_id: str, instance_key: str, tenant_id: str, project_id: str = "default",
                       principal_id: Optional[str] = None, conversation_id: Optional[str] = None,
                       task_id: Optional[str] = None, entry_revision: Optional[str] = None) -> StreamLink:
    """This worker's link to the seat serving ``instance_key``: ensured on the platform and spawned.

    The platform's ensure starts the seat (or finds it running) and answers
    its id and link secret. The ``spawn`` names the installed version's
    command and the environment this caller's instance runs with,
    credentials included; a seat already running that server answers it
    without touching the child, and one running another replaces it.

    Once per process for an installed version, a credential and a life of
    the seat: the link is kept until the seat's state stream names another
    life or says it stopped reading, the version changes, the caller's entry has another
    revision (``entry_revision``, what the worker checked before this
    call), the token the server was started with is due, or the install's
    review is another one (the seat then keeps its server and swaps its hold).
    """
    from motet.core.bundles.mcp_installs import installed_mcp_service
    from motet.core.commands.builtin.tenancy import ensure_mcp_server_seat
    from motet.core.commands.command_data_classes import EnsureMcpServerSeatData
    from motet.core.execution.workspace_seat_client import WorkspaceSeatBroker
    from motet.core.mcp.server_config import normalize_server_config_dict

    entry = installed_mcp_service(tenant_id, service_id)
    if entry is None:
        raise StreamLinkError(f"{service_id} is not installed for {tenant_id}")
    config = normalize_server_config_dict(service_id, dict(entry.get("config") or {}))
    http_url = in_seat_http_url(service_id, config)
    version = str(config.get("bundle_version") or "")
    revision = f"{version}:{entry_revision}" if entry_revision else version
    key = (tenant_id, instance_key)
    review, reviewed_as = _review_of(tenant_id, service_id, entry)
    held = _links.get(key)
    review_changed = False
    if held is not None and held[1] == revision and not _token_due(held[2]) and held[3] != reviewed_as:
        # The organization changed the server's review: the seat hears it in a new ``spawn`` and swaps its hold.
        logger.info("mcp_stream_link_review_changed", service_id=service_id, instance_key=instance_key,
                    seat_id=held[0].routing_prefix)
        review_changed = True
        _links.pop(key, None)
    elif held is not None and held[1] == revision and not _token_due(held[2]):
        try:
            still_open = held[0].is_open()
        except Exception as exc:
            # Not knowing is not open: the link is ensured again, which fails for a real cause.
            logger.warning("mcp_stream_link_state_unreadable", service_id=service_id, instance_key=instance_key,
                           error=str(exc), error_type=type(exc).__name__, exc_info=True)
            still_open = False
        if still_open:
            _follow_quietly(held[0], entry, config, principal_id=principal_id, started=False)
            keep_following(key, principal_id)
            return held[0]
        # The seat slept or serves another life: this link's key is no longer the seat's.
        logger.info("mcp_stream_link_stale", service_id=service_id, instance_key=instance_key,
                    seat_id=held[0].routing_prefix)
        _links.pop(key, None)
    # The credential first: a caller with none to use starts no seat.
    env, expires_at = _server_environment(
        service_id, config, tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
        conversation_id=conversation_id, task_id=task_id)
    from motet.core.mcp.start_failures import clear_failed_start, record_failed_start

    warm = (config.get("x-seat") or {}).get("warm", True) is not False
    answer = WorkspaceSeatBroker._dispatch(
        ensure_mcp_server_seat,
        EnsureMcpServerSeatData(
            service_id=service_id, instance_key=instance_key, tenant_id=tenant_id,
            bundle_publisher=str(config.get("bundle_publisher") or ""), bundle_version=version, warm=warm,
            # What the seat's record keeps: the idle pass discards a seat whose token was replaced since.
            entry_revision=entry_revision or "",
        ),
        tenant_id=tenant_id, timeout_seconds=300,
    )
    seat_id = str(answer.get("seat_id") or "")
    secret = str((answer.get("link") or {}).get("secret") or "")
    if not seat_id or not secret:
        raise StreamLinkError(f"the ensure for {service_id} ({instance_key}) answered no seat or no link secret")
    link = StreamLink(service_id=service_id, instance_key=instance_key, routing_prefix=seat_id, secret=secret,
                      tenant_id=tenant_id, project_id=project_id)
    try:
        ready = link.spawn(LinkSpawn(
            command=str(config["command"]), args=[str(arg) for arg in (config.get("args") or [])],
            working_dir=config.get("working_dir"), env=env, revision=revision, review=review,
            http_url=http_url, log_key=_log_key(),
        ))
    except (StreamLinkError, TimeoutError) as exc:
        # The seat is up and its server did not start. The organization's admins read this when nobody waits
        # on the call that found out. (A seat that could not be had is the seats' own report.)
        record_failed_start(tenant_id, service_id, instance_key, exc)
        raise
    if not ready.get("already"):
        clear_failed_start(tenant_id, service_id, instance_key)
    # A server that just started lists its tools once, off this call's path: what a real connection offers
    # against the stored list (a person's view, the organization's, the review's change report). One that was
    # running is listed again only when it said its tools changed since this process last listed it, or when
    # its review changed: what it lists now is then held to the new review (the view, the change report).
    _follow_quietly(link, entry, config, principal_id=principal_id,
                    started=review_changed or not ready.get("already"))
    logger.info("mcp_stream_link_ready", service_id=service_id, instance_key=instance_key, seat_id=seat_id,
                already=bool(ready.get("already")), wake_seconds=answer.get("wake_seconds"),
                credentialed=bool(config.get("auth")))
    _links[key] = (link, revision, expires_at, reviewed_as)
    keep_following(key, principal_id)
    return link


__all__ = ["CALL_TIMEOUT_SECONDS", "FOLLOW_BLOCK_SECONDS", "FOLLOW_IDLE_SECONDS", "FOLLOW_MAX_FAILURES", "FOLLOW_MAX_STREAMS",
           "SPAWN_TIMEOUT_SECONDS", "TOOLS_REFRESH_MIN_SECONDS", "StreamLink",
           "StreamLinkError", "call_watch", "ensure_stream_link", "follow_tools_mark", "forget_stream_link", "in_seat_http_url",
           "keep_following",
           "review_refusal"]
