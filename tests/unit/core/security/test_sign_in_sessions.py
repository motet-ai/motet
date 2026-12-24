"""
Motet - Sign-in session tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    Pins the refresh-handle rules of ``motet.core.security.sign_in_sessions``:
    a handle renews its session once; the handle a rotation replaced still
    renews within the grace and is reuse after it; reuse ends every session
    of that identity-provider sign-in and names their refresh tokens; an
    expired, ended or malformed handle is ``SignInEnded``; the identity
    provider's refresh token is sealed to its session; the renewal lock is
    one holder at a time.

Dependencies:
    - tests.fixtures.memory_redis: in-memory Valkey
    - platform_seal: needs ``MOTET_VAULT_MASTER_KEY``

Usage:
    pytest tests/unit/core/security/test_sign_in_sessions.py -q

Notes:
    - Time is passed to ``claim`` (``now``) instead of sleeping.
"""

from __future__ import annotations

import json
import time

import pytest

from motet.core.distributed.tenant_keys import product_key
from motet.core.security import sign_in_sessions as sessions
from motet.core.security.record_errors import RecordUnreadable
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit


@pytest.fixture
def redis(monkeypatch) -> MemoryRedis:
    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", "unit-test-master-key-0123456789abcdef")
    return MemoryRedis()


def _start(redis: MemoryRedis, sid: str | None = "sid-1", rt: str = "rt-1", principal: str = "user-1") -> str:
    return sessions.start(redis, principal, sid, rt, ttl_seconds=1800)


def test_a_handle_renews_once_and_the_rotation_keeps_the_new_refresh_token(redis) -> None:
    first = _start(redis)
    claim = sessions.claim(redis, first)
    assert (claim.principal_id, claim.session_id, claim.idp_refresh_token) == ("user-1", "sid-1", "rt-1")
    second = sessions.rotate(redis, claim, "rt-2", ttl_seconds=900)
    assert second != first and sessions.session_of(second) == sessions.session_of(first)
    assert sessions.claim(redis, second).idp_refresh_token == "rt-2"
    assert redis.ttl(product_key(f"auth:sign_in:{claim.session}")) <= 900


def test_the_replaced_handle_works_within_the_grace_and_is_reuse_after(redis) -> None:
    first = _start(redis)
    second = sessions.rotate(redis, sessions.claim(redis, first), "rt-2", ttl_seconds=1800)
    assert sessions.claim(redis, first, now=time.time() + 1).idp_refresh_token == "rt-2"
    with pytest.raises(sessions.SignInReused) as reused:
        sessions.claim(redis, first, now=time.time() + sessions.REUSE_GRACE_SECONDS + 1)
    assert reused.value.principal_id == "user-1" and reused.value.idp_refresh_tokens == ["rt-2"]
    with pytest.raises(sessions.SignInEnded):
        sessions.claim(redis, second)


def test_reuse_ends_every_session_of_that_sid_and_no_other(redis) -> None:
    browser = _start(redis)
    cli = _start(redis, rt="rt-cli")
    other_browser = _start(redis, sid="sid-2", rt="rt-other")
    someone_else = _start(redis, principal="user-2", rt="rt-u2")
    sessions.rotate(redis, sessions.claim(redis, browser), "rt-1b", ttl_seconds=1800)
    sessions.rotate(redis, sessions.claim(redis, browser, now=time.time() + 1), "rt-1c", ttl_seconds=1800)
    # ``browser`` is now two rotations old: reuse even within the grace.
    with pytest.raises(sessions.SignInReused) as reused:
        sessions.claim(redis, browser)
    assert sorted(reused.value.idp_refresh_tokens) == ["rt-1c", "rt-cli"]
    with pytest.raises(sessions.SignInEnded):
        sessions.claim(redis, cli)
    assert sessions.claim(redis, other_browser).idp_refresh_token == "rt-other"
    assert sessions.claim(redis, someone_else).idp_refresh_token == "rt-u2"


def test_a_guessed_secret_for_a_live_session_is_reuse(redis) -> None:
    handle = _start(redis)
    session, _secret = sessions.parse_handle(handle)
    with pytest.raises(sessions.SignInReused):
        sessions.claim(redis, f"mr_{session}." + "g" * 43)
    with pytest.raises(sessions.SignInEnded):
        sessions.claim(redis, handle)


@pytest.mark.parametrize("handle", [None, "", "sa_x", "mr_", "mr_nothex" + "0" * 24 + "." + "x" * 43,
                                    "mr_" + "0" * 32 + ".short", "mr_" + "0" * 32 + "." + "x" * 43])
def test_malformed_or_unknown_handles_are_ended(redis, handle) -> None:
    with pytest.raises(sessions.SignInEnded):
        sessions.claim(redis, handle)


def test_ending_all_leaves_nobody_signed_in(redis) -> None:
    handles = [_start(redis, sid="sid-1"), _start(redis, sid=None, principal="agent:x:y")]
    redis.set("motet:unrelated", "kept")
    assert sessions.end_all(redis) == 2
    for handle in handles:
        with pytest.raises(sessions.SignInEnded):
            sessions.claim(redis, handle)
    assert list(redis.scan_iter(match="*auth:sign_in*")) == [] and redis.get("motet:unrelated")
    assert sessions.end_all(redis) == 0


def test_an_expired_session_is_ended(redis) -> None:
    handle = _start(redis)
    session, _ = sessions.parse_handle(handle)
    redis.delete(product_key(f"auth:sign_in:{session}"))  # what the record's expiry does
    with pytest.raises(sessions.SignInEnded):
        sessions.claim(redis, handle)


def test_end_person_session_ends_that_sid_and_returns_its_refresh_tokens(redis) -> None:
    a, b = _start(redis, rt="rt-a"), _start(redis, rt="rt-b")
    kept = _start(redis, sid="sid-2", rt="rt-kept")
    assert sorted(sessions.end_person_session(redis, "user-1", "sid-1")) == ["rt-a", "rt-b"]
    for handle in (a, b):
        with pytest.raises(sessions.SignInEnded):
            sessions.claim(redis, handle)
    assert sessions.claim(redis, kept).idp_refresh_token == "rt-kept"
    assert sessions.end_person_session(redis, "user-1", "sid-1") == []


def test_ending_a_person_ends_every_sign_in_of_theirs_and_nobody_elses(redis) -> None:
    mine = [_start(redis, rt="rt-a"), _start(redis, sid="sid-2", rt="rt-b"), _start(redis, sid=None, rt="rt-c")]
    # Ids that begin the same way, or that would match as a pattern, are other people.
    others = [_start(redis, principal="user-1:x", rt="rt-x"), _start(redis, principal="user-10", rt="rt-y"),
              _start(redis, principal="user-?", rt="rt-z")]
    assert sorted(sessions.end_person(redis, "user-1")) == ["rt-a", "rt-b", "rt-c"]
    for handle in mine:
        with pytest.raises(sessions.SignInEnded):
            sessions.claim(redis, handle)
    for handle, token in zip(others, ("rt-x", "rt-y", "rt-z")):
        assert sessions.claim(redis, handle).idp_refresh_token == token
    assert sessions.end_person(redis, "user-1") == []
    assert sessions.end_person(redis, "user-*") == []  # a pattern is a name, not a search
    assert sessions.end_person(redis, "user-?") == ["rt-z"]


def test_the_refresh_token_is_sealed_to_its_session(redis) -> None:
    a, b = _start(redis, rt="rt-a"), _start(redis, rt="rt-b")
    key_a = product_key(f"auth:sign_in:{sessions.session_of(a)}")
    key_b = product_key(f"auth:sign_in:{sessions.session_of(b)}")
    assert "rt-a" not in redis.get(key_a)
    record_a, record_b = json.loads(redis.get(key_a)), json.loads(redis.get(key_b))
    record_b["refresh_token"] = record_a["refresh_token"]  # copied under another session's key
    redis.setex(key_b, 600, json.dumps(record_b))
    with pytest.raises(RecordUnreadable):
        sessions.claim(redis, b)
    redis.setex(key_a, 600, "not json")
    with pytest.raises(RecordUnreadable):
        sessions.claim(redis, a)


def test_the_renewal_lock_has_one_holder(redis) -> None:
    session = sessions.session_of(_start(redis))
    token = sessions.lock(redis, session)
    assert token and sessions.lock(redis, session) is None
    sessions.unlock(redis, session, "someone-else")
    assert sessions.lock(redis, session) is None
    sessions.unlock(redis, session, token)
    assert sessions.lock(redis, session)


def test_a_session_needs_a_lifetime(redis) -> None:
    with pytest.raises(ValueError):
        sessions.start(redis, "user-1", "sid-1", "rt", ttl_seconds=0)
