"""
Motet - Tests: a worker acting on a server's "my tools changed"

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    The worker's end of a stream link reads, with the link's state, when
    the server last said its tools changed, and lists the server again
    when that names a moment this process has not acted on: once per
    change and not on every call, one listing at a time, at most one
    every ``TOOLS_REFRESH_MIN_SECONDS``, and again after a listing that
    failed. A server this worker's ``spawn`` started is listed once.
    Between calls, one follower thread waits in a blocking read for the
    seats of the links the process called lately to append an event to
    their event streams, so a change no later call follows is listed
    when it is announced, and one inside the listing interval when the interval
    ends. The thread ends before a snapshot of the worker.

Dependencies:
    - motet.core.mcp.stream_link_client: ``follow_tools_mark`` and ``StreamLink.is_open``
    - motet.core.mcp.link_tool_view: the listing, replaced by a recorder

Usage:
    pytest tests/unit/core/mcp/test_stream_link_tools_mark.py -q

Notes:
    - ``Listings`` stands in for ``refresh_in_background``: it records each
      listing and finishes it when the test says so.
    - The state entry is read from a stand-in Valkey pipeline.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

import pytest

from motet.core.mcp import link_tool_view
from motet.core.mcp import stream_link_client as client

pytestmark = pytest.mark.unit

ENTRY = {"config": {"transport": "stdio", "command": "srv", "visibility": "project"},
         "tools": [{"name": "a", "inputSchema": {"type": "object"}}], "list_version": "v1:x:2", "trust_changes": True}
CONFIG = dict(ENTRY["config"])


class Listings:
    def __init__(self) -> None:
        self.begun: List[Dict[str, Any]] = []
        self._done: List[Callable[[bool], None]] = []

    def __call__(self, link: Any, service_id: str, config: Dict[str, Any], *, tenant_id: str,
                 principal_id: Optional[str], baseline: List[Dict[str, Any]], review: Any = None,
                 on_done: Optional[Callable[[bool], None]] = None, project_id: Optional[str] = None) -> None:
        self.begun.append({"service_id": service_id, "tenant_id": tenant_id, "principal_id": principal_id,
                           "baseline": baseline, "review": review, "project_id": project_id})
        assert on_done is not None
        self._done.append(on_done)

    def finish(self, succeeded: bool = True) -> None:
        self._done.pop(0)(succeeded)


@pytest.fixture
def listings(monkeypatch: pytest.MonkeyPatch) -> Listings:
    found = Listings()
    monkeypatch.setattr(link_tool_view, "refresh_in_background", found)
    monkeypatch.setattr(client, "TOOLS_REFRESH_MIN_SECONDS", 0.0)
    for held in (client._tools_acted, client._tools_listing, client._tools_busy):
        held.clear()
    return found


def _link(marker: str = "", instance_key: str = "srv:acme") -> Any:
    return SimpleNamespace(tenant_id="acme", instance_key=instance_key, service_id="srv", tools_marker=marker,
                           project_id="default")


def _follow(link: Any, *, started: bool = False, principal_id: Optional[str] = None) -> bool:
    return client.follow_tools_mark(link, ENTRY, CONFIG, principal_id=principal_id, started=started)


def test_a_server_that_announced_nothing_is_not_listed_again(listings: Listings) -> None:
    assert _follow(_link("")) is False and listings.begun == []


def test_a_change_is_acted_on_once_and_not_on_every_call(listings: Listings) -> None:
    link = _link("1700000000001")
    assert _follow(link, principal_id="u1") is True
    listings.finish()
    for _ in range(5):  # every later call reads the same mark
        assert _follow(link) is False
    assert len(listings.begun) == 1
    assert listings.begun[0]["baseline"] == ENTRY["tools"] and listings.begun[0]["principal_id"] == "u1"
    assert listings.begun[0]["review"]["trust"] == "all"  # the listing runs under the install's rule

    link.tools_marker = "1700000000002"  # the server announced again
    assert _follow(link) is True and len(listings.begun) == 2


def test_one_listing_at_a_time_and_a_mark_seen_meanwhile_waits_for_a_later_call(listings: Listings) -> None:
    link = _link("1")
    assert _follow(link) is True
    link.tools_marker = "2"
    assert _follow(link) is False  # the first listing is still under way
    listings.finish()
    assert _follow(link) is True and len(listings.begun) == 2  # the later call acts on the newer mark


def test_a_server_that_announces_without_pause_is_listed_at_most_once_per_interval(
        listings: Listings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "TOOLS_REFRESH_MIN_SECONDS", 3600.0)
    link = _link("1")
    assert _follow(link) is True
    listings.finish()
    for mark in ("2", "3", "4"):
        link.tools_marker = mark
        assert _follow(link) is False
    assert len(listings.begun) == 1


def test_a_listing_that_failed_leaves_the_mark_for_a_later_call(listings: Listings) -> None:
    link = _link("1")
    assert _follow(link) is True
    listings.finish(succeeded=False)
    assert _follow(link) is True and len(listings.begun) == 2
    listings.finish()
    assert _follow(link) is False


def test_a_server_this_worker_started_is_listed_once_and_its_mark_counts_as_acted_on(listings: Listings) -> None:
    link = _link("7")
    assert _follow(link, started=True) is True
    listings.finish()
    assert _follow(link) is False and len(listings.begun) == 1
    # A start with no mark at all is listed too: a server that changed without announcing it is picked up there.
    other = _link("", instance_key="srv:acme:other")
    assert _follow(other, started=True) is True and len(listings.begun) == 2


def test_each_instance_is_followed_on_its_own(listings: Listings) -> None:
    assert _follow(_link("1", "srv:acme:u1")) is True
    assert _follow(_link("1", "srv:acme:u2")) is True
    assert len(listings.begun) == 2


def test_a_listing_that_cannot_begin_never_fails_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("no thread")

    for held in (client._tools_acted, client._tools_listing, client._tools_busy):
        held.clear()
    monkeypatch.setattr(link_tool_view, "refresh_in_background", _boom)
    client._follow_quietly(_link("1"), ENTRY, CONFIG, principal_id=None, started=False)
    assert client._tools_busy == set()  # and the next call may try again


class _Pipe:
    def __init__(self, entry: Dict[str, str]) -> None:
        self._entry = entry

    def xrevrange(self, *_a: Any, **_k: Any) -> None:
        pass

    time = xinfo_consumers = xrevrange

    def execute(self, raise_on_error: bool = False) -> List[Any]:
        return [[(b"1700000000000-0", self._entry)], (1700000000, 0), [{"idle": 10}]]


def test_the_state_entry_read_before_a_call_carries_the_servers_mark() -> None:
    entry: Dict[str, str] = {"life": "L1", "state": "open"}
    redis = SimpleNamespace(pipeline=lambda transaction=False: _Pipe(entry))
    link = client.StreamLink(service_id="srv", instance_key="srv:acme", routing_prefix="mcp_seat1", secret="s3cret",
                             tenant_id="acme", redis_client=redis)
    link.life = "L1"
    assert link.is_open() and link.tools_marker == ""
    entry["tools"] = "1700000000123"
    assert link.is_open() and link.tools_marker == "1700000000123"


# --- between calls: the follower reads each link this worker used lately ---


def _real_link(entry: Optional[Dict[str, str]], *, life: str = "L1", wrote: Optional[List[Any]] = None) -> Any:
    """A link over a stand-in Valkey: ``entry`` is its state entry; ``wrote`` says, per blocking read, whether
    the seat wrote in that wait (none given: it never does, and the read returns at once)."""
    waits = list(wrote or [])

    def _xread(streams: Dict[str, str], count: int = 1, block: int = 0) -> List[Any]:
        kind = waits.pop(0) if waits else False
        if kind:
            fields = {"message_type": "events", **({b"event_type": kind.encode()} if isinstance(kind, str) else {})}
            return [(name.encode(), [(b"1700000000001-0", fields)]) for name in streams]
        return []

    def _xrevrange(stream: str, *_a: Any, **_k: Any) -> List[Any]:
        if stream.endswith("-events"):
            return [(b"1700000000000-5", {"message_type": "events"})] if entry is not None else []
        return [(b"1700000000000-0", entry)] if entry is not None else []

    redis = SimpleNamespace(xrevrange=_xrevrange, xread=_xread)
    link = client.StreamLink(service_id="srv", instance_key="srv:acme:u1", routing_prefix="mcp_seat1", secret="s3cret",
                             tenant_id="acme", redis_client=redis)
    link.life = life
    return link


@pytest.fixture
def followed(listings: Listings, monkeypatch: pytest.MonkeyPatch) -> Listings:
    from motet.core.bundles import mcp_installs

    monkeypatch.setattr(mcp_installs, "installed_mcp_service", lambda tenant, service: ENTRY)
    monkeypatch.setattr(client, "_links", {})
    monkeypatch.setattr(client, "_followed", {})
    monkeypatch.setattr(client, "_tools_failures", {})
    return listings


def test_a_links_mark_is_read_from_its_state_entry() -> None:
    entry = {"life": "L1", "state": "open", "tools": "1700000000123"}
    link = _real_link(entry)
    assert link.read_tools_marker() == "1700000000123" and link.tools_marker == "1700000000123"
    assert link.start_event_cursor() == "1700000000000-5"  # the newest event: where a blocking read starts
    assert _real_link(None).start_event_cursor() == "0-0"  # a seat that wrote no event yet
    assert link.events_stream != link.state_stream and link.events_stream.endswith("-events")
    assert _real_link({"life": "L1", "state": "open"}).read_tools_marker() == ""  # serving, nothing announced
    assert _real_link({"life": "L2", "state": "open", "tools": "9"}).read_tools_marker() is None  # another life
    assert _real_link({"life": "L1", "state": "closed", "tools": "9"}).read_tools_marker() is None
    assert _real_link(None).read_tools_marker() is None


def test_a_change_with_no_call_after_it_is_listed_for_the_links_person(followed: Listings) -> None:
    entry = {"life": "L1", "state": "open"}
    link = _real_link(entry)
    key = ("acme", "srv:acme:u1")
    client._links[key] = (link, "v1", None, "r1")
    client._followed[key] = ("u1", 0.0)

    assert client._follow_once(key, "u1") is False
    assert followed.begun == []  # nothing announced

    entry["tools"] = "1700000000123"  # the server said its tools changed; nobody calls it
    assert client._follow_once(key, "u1") is True  # a listing began: read again until the mark is acted on
    assert len(followed.begun) == 1 and followed.begun[0]["principal_id"] == "u1"
    followed.finish()
    assert client._follow_once(key, "u1") is False
    assert len(followed.begun) == 1  # the same mark is acted on once


def test_a_change_inside_the_listing_interval_is_listed_when_the_interval_ends(
        followed: Listings, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = {"life": "L1", "state": "open", "tools": "1"}
    link = _real_link(entry)
    key = ("acme", "srv:acme:u1")
    client._links[key] = (link, "v1", None, "r1")
    client._followed[key] = ("u1", 0.0)
    client._follow_once(key, "u1")
    followed.finish()
    monkeypatch.setattr(client, "TOOLS_REFRESH_MIN_SECONDS", 3600.0)
    entry["tools"] = "2"
    assert client._follow_once(key, "u1") is True  # too soon: unacted, so the next turn reads again
    assert len(followed.begun) == 1 and key in client._followed
    monkeypatch.setattr(client, "TOOLS_REFRESH_MIN_SECONDS", 0.0)  # the interval ended
    client._follow_once(key, "u1")
    assert len(followed.begun) == 2


def test_a_link_that_is_gone_or_serves_another_life_or_cannot_be_read_is_no_longer_followed(followed: Listings) -> None:
    key = ("acme", "srv:acme:u1")
    client._followed[key] = ("u1", 0.0)
    client._follow_once(key, "u1")  # this process holds no such link
    assert key not in client._followed

    client._links[key] = (_real_link({"life": "L2", "state": "open", "tools": "5"}), "v1", None, "r1")
    client._followed[key] = ("u1", 0.0)
    client._follow_once(key, "u1")
    assert key not in client._followed and followed.begun == []

    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey is away")

    broken = _real_link({"life": "L1", "state": "open"})
    broken._redis = SimpleNamespace(xrevrange=_down)
    client._links[key] = (broken, "v1", None, "r1")
    client._followed[key] = ("u1", 0.0)
    client._follow_once(key, "u1")  # logged, never raised
    assert key not in client._followed and followed.begun == []


def test_a_listing_that_keeps_failing_waits_for_the_links_next_call(followed: Listings) -> None:
    entry = {"life": "L1", "state": "open", "tools": "7"}
    key = ("acme", "srv:acme:u1")
    client._links[key] = (_real_link(entry), "v1", None, "r1")
    client._followed[key] = ("u1", 0.0)
    for _ in range(client.FOLLOW_MAX_FAILURES):
        assert client._follow_once(key, "u1") is True
        followed.finish(False)
    assert client._follow_once(key, "u1") is False
    assert key not in client._followed and len(followed.begun) == client.FOLLOW_MAX_FAILURES


def test_the_wait_ends_when_a_seat_writes_and_names_whose_link_it_was(followed: Listings) -> None:
    entry = {"life": "L1", "state": "open"}
    key = ("acme", "srv:acme:u1")
    link = _real_link(entry, wrote=[False, True])
    client._links[key] = (link, "v1", None, "r1")
    assert client._wait_for_events([key]) == set()  # its events were never read: nothing to wait from
    assert client._start_events(key) is True
    assert client._wait_for_events([key]) == set()  # the seat appended nothing in this wait
    assert client._wait_for_events([key]) == {key}  # it did: this link's state is read next
    assert link.event_cursor == "1700000000001-0"  # and the next wait starts after that event


def test_a_wait_that_fails_stops_following_that_tenants_links(followed: Listings) -> None:
    def _down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("valkey is away")

    key = ("acme", "srv:acme:u1")
    link = _real_link({"life": "L1", "state": "open"})
    link.start_event_cursor()
    link._redis.xread = _down
    client._links[key] = (link, "v1", None, "r1")
    client._followed[key] = ("u1", 0.0)
    assert client._wait_for_events([key]) == set()  # logged, never raised
    assert key not in client._followed

    link._redis.xrevrange = _down  # and a link whose events cannot be read at all is not followed
    client._followed[key] = ("u1", 0.0)
    assert client._start_events(key) is False and key not in client._followed


def test_one_follower_is_woken_by_the_seats_write_and_ends_when_no_link_is_followed(
        followed: Listings, monkeypatch: pytest.MonkeyPatch) -> None:
    import time as clock

    monkeypatch.setattr(client, "FOLLOW_BLOCK_SECONDS", 0.02)
    monkeypatch.setattr(client, "_follower", None)
    entry = {"life": "L1", "state": "open"}
    key = ("acme", "srv:acme:u1")
    link = _real_link(entry)
    seat = {"wrote": False}

    def _xread(streams: Dict[str, str], count: int = 1, block: int = 0) -> List[Any]:
        clock.sleep(block / 1000)
        if seat["wrote"]:
            seat["wrote"] = False
            return [(name.encode(), [(b"1700000000001-0", {"message_type": "events"})]) for name in streams]
        return []

    link._redis.xread = _xread
    client._links[key] = (link, "v1", None, "r1")

    client.keep_following(key, "u1")
    first = client._follower
    client.keep_following(key, "u1")
    assert client._follower is first  # one thread however many calls
    clock.sleep(0.1)
    assert followed.begun == []  # nothing announced: the follower only waits
    entry["tools"] = "1700000000123"  # the server announces; its seat writes the entry
    seat["wrote"] = True

    deadline = clock.monotonic() + 5
    while not followed.begun and clock.monotonic() < deadline:
        clock.sleep(0.01)
    assert len(followed.begun) == 1 and followed.begun[0]["principal_id"] == "u1"

    monkeypatch.setattr(client, "FOLLOW_IDLE_SECONDS", 0.0)  # nobody called the link lately
    deadline = clock.monotonic() + 5
    while client._follower is not None and clock.monotonic() < deadline:
        clock.sleep(0.01)
    assert client._follower is None and client._followed == {}


def test_a_worker_about_to_be_snapshotted_waits_for_its_follower_to_end(
        followed: Listings, monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp import stream_link

    monkeypatch.setattr(client, "FOLLOW_BLOCK_SECONDS", 0.02)
    monkeypatch.setattr(client, "_follower", None)
    monkeypatch.setattr(stream_link, "forget_link_key", lambda _seat: None)
    key = ("acme", "srv:acme:u1")
    client._links[key] = (_real_link({"life": "L1", "state": "open"}), "v1", None, "r1")
    client.keep_following(key, "u1")
    thread = client._follower
    assert client._drop_links_for_snapshot() is True
    assert not thread.is_alive() and client._followed == {} and client._links == {}


def test_a_progress_report_is_kept_only_when_it_names_a_call_and_an_amount() -> None:
    from motet.core.mcp.stream_link import PROGRESS_MESSAGE_MAX, progress_event, progress_line

    assert progress_event({"progressToken": 7, "progress": 2, "message": " a\tb\x1b[0m\n" + "x" * 500}) == {
        "request_id": "7", "progress": 2, "total": None, "message": ("a b [0m " + "x" * 500)[:PROGRESS_MESSAGE_MAX]}
    for bad in (None, [], {"progress": 1}, {"progressToken": "t"}, {"progressToken": "t", "progress": "half"},
                {"progressToken": "t", "progress": True}, {"progressToken": "t", "progress": float("nan")},
                {"progressToken": "t", "progress": -1}):
        assert progress_event(bad) is None
    assert progress_line({"progress": 12, "total": None, "message": "pages"}) == "12 pages\n"
    assert progress_line({"progress": 5, "total": 2, "message": ""}) == "100%\n"
    assert progress_line({"progress": "x"}) == ""


class _Card:
    """A running tool call with a card, as ``core.tool_execution`` sets one up: its sink and its frames."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **motet_fields: Any) -> None:
        from motet.core.commands import context
        from motet.core.tools import tool_output

        self.shown: List[Any] = []
        self.frames: List[Any] = []
        self.motet = SimpleNamespace(
            tenant_id="acme", project_id="default", principal_id="ada", _command=None,
            stream_event=lambda name, stream_key=None, data="": self.frames.append((name, json.loads(data))),
            **motet_fields)
        monkeypatch.setattr(tool_output, "tool_output_sink",
                            lambda: lambda stream, text: self.shown.append((stream, text)))
        monkeypatch.setattr(context, "get_motet_context_optional", lambda: self.motet)
        token = tool_output._RUNNING.set(tool_output.ToolCall("mcp.srv.ask", "call-1", None))
        self._reset = lambda: tool_output._RUNNING.reset(token)


def test_a_calls_progress_goes_on_its_card_and_a_look_that_fails_does_not_end_the_wait(
        monkeypatch: pytest.MonkeyPatch) -> None:
    class _Link:
        service_id = "srv"
        looks: List[str] = []

        def call_events(self, request_id: str, cursor: str) -> Any:
            self.looks.append(cursor)
            if len(self.looks) == 2:
                raise ConnectionError("valkey away")
            return "5-0", [("progress", {"progress": 1, "total": 4, "message": "one"}), ("progress", {"progress": "bad"})]

    assert client.call_watch(_Link(), "r1", "3-0") is None  # no card to show it on
    card = _Card(monkeypatch)
    try:
        look = client.call_watch(_Link(), "r1", "3-0")
        assert look is not None
        assert [look(), look(), look()] == [0.0, 0.0, 0.0]  # nothing holds the call open
        assert _Link.looks == ["3-0", "5-0", "5-0"]
        assert card.shown == [("progress", "25% one\n"), ("progress", "25% one\n")]
    finally:
        card._reset()


def test_a_servers_question_is_put_to_the_person_and_their_answer_sent_back(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import mcp_installs
    from motet.core.mcp import asks
    from tests.fixtures.memory_redis import MemoryRedis

    store = MemoryRedis()
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: store)
    monkeypatch.setattr(asks, "_seal", lambda content, **_k: dict(content))
    monkeypatch.setattr(asks, "_open", lambda sealed, **_k: dict(sealed))
    installed: Dict[str, Any] = {}
    monkeypatch.setattr(mcp_installs, "installed_mcp_service", lambda tenant, service: installed)
    question = {"ask_id": "q1", "request_id": "r1", "message": "Which city?",
                "schema": {"type": "object", "required": ["city"], "properties": {"city": {"type": "string"}}}}

    class _Link:
        service_id = "srv"

        def __init__(self) -> None:
            self.events: List[Any] = [("elicitation", question)]
            self.answers: List[Any] = []

        def call_events(self, request_id: str, cursor: str) -> Any:
            events, self.events = self.events, []
            return "9-0", events

        def answer(self, ask_id: str, action: str, content: Any = None) -> bool:
            self.answers.append((ask_id, action, content))
            return True

    card = _Card(monkeypatch)
    try:
        link = _Link()
        look = client.call_watch(link, "r1", "3-0")
        assert look is not None
        held = look()
        assert held > 0 and link.answers == []  # the call is waited for while the question is open
        [(name, frame)] = card.frames
        assert name == "tool_question" and (frame["ask_id"], frame["message"], frame["server_id"]) == (
            "q1", "Which city?", "srv")
        assert frame["tool_call_id"] == "call-1" and frame["answer"] == "/api/v1/mcp/asks/q1"
        assert look() == held  # still open: asked once, not again
        # Another person cannot answer, a field the question did not name is refused, and the person's answer is taken.
        with pytest.raises(asks.AskError) as refused:
            asks.answer("acme", "q1", principal_id="bob", action="accept", content={"city": "Boston"})
        assert refused.value.code == "not_yours"
        with pytest.raises(asks.AskError) as invalid:
            asks.answer("acme", "q1", principal_id="ada", action="accept", content={"city": "Boston", "x": 1})
        assert invalid.value.code == "invalid"
        asks.answer("acme", "q1", principal_id="ada", action="accept", content={"city": "Boston"})
        with pytest.raises(asks.AskError) as again:
            asks.answer("acme", "q1", principal_id="ada", action="decline")
        assert again.value.code == "closed"
        assert look() == 0.0 and link.answers == [("q1", "accept", {"city": "Boston"})]
        assert card.frames[-1][1] == {"tool_name": "mcp.srv.ask", "tool_call_id": "call-1", "ask_id": "q1",
                                      "closed": True, "action": "accept"}
        assert store.get(asks.ask_key("acme", "q1")) is None

        # A server the organization turned questions off for is declined without asking; so is a run with no person.
        installed["questions_off"] = True
        link.events = [("elicitation", {**question, "ask_id": "q2"})]
        frames_before = len(card.frames)
        assert look() == 0.0 and link.answers[-1] == ("q2", "decline", None) and len(card.frames) == frames_before
        # The server only says it got no answer, so Motet adds why to the call's result for the agent.
        assert look.notes == [asks.declined_note("the organization turned this server's questions off")]
        assert "will be declined the same way" in look.notes[0]
        installed.clear()
        card.motet._command = SimpleNamespace(distributed_context=SimpleNamespace(metadata={}, schedule_id="s1"))
        link.events = [("elicitation", {**question, "ask_id": "q3"})]
        assert look() == 0.0 and link.answers[-1] == ("q3", "decline", None)
        assert "a schedule's run has nobody waiting" in look.notes[-1] and len(look.notes) == 2

        # A question still open when the call ends is closed on the card.
        card.motet._command = None
        link.events = [("elicitation", {**question, "ask_id": "q4"})]
        assert look() > 0
        look.done()
        assert card.frames[-1][1]["closed"] is True and card.frames[-1][1]["action"] == "cancel"

        # A question nobody answered in time is said so too; one the person answered or declined adds nothing.
        link.events = [("elicitation", {**question, "ask_id": "q5"})]
        assert look() > 0 and len(look.notes) == 2
        monkeypatch.setattr(client.time, "time", lambda: 4_000_000_000.0)
        assert look() == 0.0 and look.notes[-1] == asks.UNANSWERED_NOTE
    finally:
        card._reset()


def test_a_calls_progress_and_a_health_check_do_not_have_the_tools_looked_at(followed: Listings) -> None:
    key = ("acme", "srv:acme:u1")
    link = _real_link({"life": "L1", "state": "open"}, wrote=["progress", "health_check", "tools_changed", "started"])
    client._links[key] = (link, "v1", None, "r1")
    assert client._start_events(key) is True
    assert client._wait_for_events([key]) == set() and link.event_cursor == "1700000000001-0"  # read past, not acted on
    assert client._wait_for_events([key]) == set()
    assert client._wait_for_events([key]) == {key}
    assert client._wait_for_events([key]) == {key}  # any other kind may be about the server


def test_one_wait_names_every_server_a_busy_worker_follows(followed: Listings) -> None:
    named: List[int] = []
    keys = []
    for n in range(300):  # one person's browser each
        key = ("acme", f"srv:acme:u{n}")
        link = client.StreamLink(service_id="srv", instance_key=key[1], routing_prefix=f"mcp_seat{n}", secret="s",
                                 tenant_id="acme", redis_client=SimpleNamespace(
                                     xread=lambda streams, count=1, block=0: named.append(len(streams)) or []))
        link.event_cursor = "0-0"
        client._links[key] = (link, "v1", None, "r1")
        keys.append(key)
    assert client._wait_for_events(keys) == set() and named == [300]


def test_a_call_never_opens_another_calls_events_on_a_shared_instance() -> None:
    """Each event about a call names it in a plain field: of 100 calls' progress, a worker opens its own only."""
    entries = [(f"7-{n}".encode(), {"event_type": "progress", "call": f"r{n}", "_envelope": "sealed"})
               for n in range(100)]
    entries.append((b"7-100", {"event_type": "elicitation", "call": "r7", "_envelope": "sealed"}))
    entries.append((b"7-101", {"event_type": "health_check", "_envelope": "sealed"}))
    redis = SimpleNamespace(xread=lambda streams, count=1: [("events", entries)])
    link = client.StreamLink(service_id="srv", instance_key="srv:acme", routing_prefix="mcp_seat9", secret="s",
                             tenant_id="acme", redis_client=redis)
    opened: List[Any] = []

    def _open(raw: Any) -> Dict[str, Any]:
        opened.append(raw["call"])
        return {"event_type": raw["event_type"], "event_data": {"request_id": raw["call"], "progress": 1}}

    link.open_event = _open  # type: ignore[method-assign]
    cursor, events = link.call_events("r7", "6-0")
    assert opened == ["r7", "r7"] and [kind for kind, _data in events] == ["progress", "elicitation"]
    assert cursor == "7-101"  # read past the rest
