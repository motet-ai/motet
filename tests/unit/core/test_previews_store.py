"""
Motet - The preview store: records, dial tokens, tickets, sessions and the relay's announcement

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    ``PreviewStore`` on ``MemoryRedis``. Covered: a record is created open
    under its tenant and listed for its conversation, newest first; only
    the hash of its dial token is stored, and the token opens only that
    preview while it is open; ``end`` keeps the first reason; an open
    record unused for ``PREVIEW_IDLE_S`` reads as ended ``expired``; a
    conversation holds at most ``MAX_OPEN_PER_CONVERSATION`` open; a
    ticket is spent once; a session slides; ids and hosts round trip
    through ``preview_url`` and ``preview_id_of_host``; ``relay`` is None
    until the relay announces itself.

Dependencies:
    - motet.core.previews.store
    - tests.fixtures.memory_redis: MemoryRedis

Usage:
    pytest tests/unit/core/test_previews_store.py -q
"""

from __future__ import annotations

import json
import time
from typing import Optional

import pytest

from motet.core.previews import store as st
from tests.fixtures.memory_redis import MemoryRedis


@pytest.fixture
def store() -> st.PreviewStore:
    return st.PreviewStore(MemoryRedis())


def _open(store: st.PreviewStore, conversation: str = "c1", now: Optional[float] = None) -> st.PreviewRecord:
    record, _token = store.create(tenant_id="acme", project_id="p1", conversation_id=conversation, owner_id="u1",
                                  process="web", port=5173, now=now)
    return record


def test_a_record_is_open_under_its_tenant_and_stores_only_its_dial_tokens_hash(store: st.PreviewStore) -> None:
    record, token = store.create(tenant_id="acme", project_id="p1", conversation_id="c1", owner_id="u1",
                                 process="web", port=5173)
    assert st.valid_id(record.id) and record.is_open and record.port == 5173
    raw = store.redis.get(f"acme:previews:rec:{record.id}")
    assert raw is not None and token.split(".", 1)[1] not in raw
    assert token.startswith("acme.") and "dial_token_hash" not in record.public()
    assert store.verify_dial(token, record.id).id == record.id
    assert store.verify_dial(token, st.new_id()) is None
    assert store.verify_dial("acme.not-the-secret-at-all", record.id) is None
    assert store.verify_dial("other." + token.split(".", 1)[1], record.id) is None
    store.end("acme", record.id, "closed")
    assert store.verify_dial(token, record.id) is None


def test_a_conversation_lists_its_previews_newest_first_and_end_keeps_the_first_reason(store: st.PreviewStore) -> None:
    t = time.time()
    first, second = _open(store, now=t - 10), _open(store, now=t)
    _open(store, conversation="c2")
    assert [r.id for r in store.for_conversation("acme", "c1")] == [second.id, first.id]
    assert store.end("acme", first.id, "closed").ended_reason == "closed"
    assert store.end("acme", first.id, "reset").ended_reason == "closed"
    ended = store.end_for_conversations("acme", ["c1"], "conversation_deleted")
    assert ended == [second.id]
    assert {r.ended_reason for r in store.for_conversation("acme", "c1")} == {"closed",
                                                                                         "conversation_deleted"}
    assert store.get("acme", first.id).public()["ended_because"] == "it was closed"


def test_an_unused_preview_expires_when_read_and_a_request_keeps_it(store: st.PreviewStore) -> None:
    kept, idle = _open(store, now=1000.0), _open(store, now=1000.0)
    store.update("acme", kept.id, last_request_at=1000.0 + st.PREVIEW_IDLE_S - 10)
    later = 1000.0 + st.PREVIEW_IDLE_S + 1
    assert store.get("acme", idle.id, now=later).ended_reason == "expired"
    assert store.get("acme", kept.id, now=later).is_open
    assert store.update("acme", idle.id, live=True) is None
    with pytest.raises(ValueError):
        store.update("acme", kept.id, owner_id="u2")


def test_a_conversation_holds_a_bounded_number_of_open_previews(store: st.PreviewStore) -> None:
    opened = [_open(store) for _ in range(st.MAX_OPEN_PER_CONVERSATION)]
    with pytest.raises(st.PreviewRefused, match="at most"):
        _open(store)
    store.end("acme", opened[0].id, "closed")
    _open(store)


def test_discard_forgets_a_record_and_its_listing(store: st.PreviewStore) -> None:
    record = _open(store)
    store.discard("acme", record.id)
    assert store.get("acme", record.id) is None and store.for_conversation("acme", "c1") == []


def test_a_ticket_is_spent_once_and_a_session_slides(store: st.PreviewStore) -> None:
    record = _open(store)
    ticket = store.mint_ticket("acme", record.id, "u1")
    grant = store.spend_ticket(ticket)
    assert grant == st.Grant("acme", record.id, "u1")
    assert store.spend_ticket(ticket) is None
    assert store.spend_ticket("acme.forged-forged-forged") is None and store.spend_ticket("nodot") is None
    cookie = store.open_session(grant)
    key = next(k for k in store.redis._data if k.startswith("motet:preview_session:"))
    assert cookie not in key and json.loads(store.redis.get(key))["preview_id"] == record.id
    store.redis.expire(key, 5)
    assert store.session(cookie) == grant and store.redis.ttl(key) > 5
    assert store.session("x" * 40) is None and store.session("") is None


def test_urls_and_hosts_round_trip_under_the_base_url() -> None:
    pid = st.new_id()
    assert st.preview_url("https://preview.example", pid) == f"https://p-{pid}.preview.example/"
    assert st.preview_url("http://preview.localhost:8095", pid, "/a?b") == f"http://p-{pid}.preview.localhost:8095/a?b"
    assert st.preview_id_of_host(f"p-{pid}.preview.localhost:8095", "http://preview.localhost:8095") == pid
    assert st.preview_id_of_host(f"P-{pid.upper()}.Preview.Example", "https://preview.example") == pid
    assert st.preview_id_of_host(f"p-{pid}.evil.example", "https://preview.example") is None
    assert st.preview_id_of_host("p-short.preview.example", "https://preview.example") is None
    assert st.preview_id_of_host("preview.example", "https://preview.example") is None


def test_the_relay_is_none_until_it_announces_itself(store: st.PreviewStore) -> None:
    assert store.relay() is None
    store.announce_relay(st.RelaySettings(base_url="https://preview.example", dial="tls://motet.example:6395"))
    assert store.relay() == st.RelaySettings(base_url="https://preview.example", dial="tls://motet.example:6395")
