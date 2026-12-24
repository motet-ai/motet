"""
Motet - Sign-in sessions: the refresh credential a browser or the CLI holds

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-18

Description:
    A person's sign-in (one browser, or one ``motet auth login``) is kept
    as a sign-in session: the identity provider's refresh token, sealed,
    and the hash of the one refresh handle that may renew it. The handle
    (``mr_<session>.<secret>``) is the only refresh credential that leaves
    the server: a browser holds it in an HttpOnly cookie, the CLI in its
    credentials file. Each use rotates it; a handle used after it was
    replaced ends the sign-in, since only a copy can still hold it.

Dependencies:
    - motet.core.security.platform_seal: seals the identity provider's
      refresh token, bound to its session id
    - motet.core.distributed.tenant_keys.product_key: platform key names
      (``motet:auth:*``, which seats never reach)
    - motet.core.security.record_errors: a stored session that does not
      open is ``RecordUnreadable``, never "signed out"

Usage:
    from motet.core.security import sign_in_sessions as sessions

    handle = sessions.start(redis, principal_id, sid, idp_refresh_token, ttl_seconds=1800)
    claim = sessions.claim(redis, handle)            # raises SignInEnded / SignInReused
    new_handle = sessions.rotate(redis, claim, next_idp_refresh_token, ttl_seconds=1800)
    sessions.end_person_session(redis, principal_id, sid)   # sign-out
    sessions.end_person(redis, principal_id)                # sign-out everywhere

Notes:
    - Keys: ``motet:auth:sign_in:{session}`` holds the session (principal,
      identity-provider ``sid``, sealed refresh token, the current and the
      previous handle hash, when it last rotated) and lives as long as the
      identity provider's refresh token (``refresh_expires_in``).
      ``motet:auth:sign_ins:{principal}:{sid}`` lists the sessions of one
      identity-provider sign-in (a browser and a CLI signed in through it
      share the ``sid``), so a sign-out ends them all.
    - A handle whose secret is the current one renews the session. The one
      it replaced is accepted for ``REUSE_GRACE_SECONDS`` after the
      rotation (an answer lost on the way back); any other secret for the
      session is reuse: every session of that identity-provider sign-in
      is ended and ``SignInReused`` names the refresh token the caller
      ends at the identity provider.
    - ``lock`` serializes renewals of one session (a SET NX with a short
      expiry on the same client), so two requests never both renew from
      the same state.
    - Only the handle's SHA-256 is stored; the identity provider's refresh
      token is sealed (purpose ``auth.refresh_token``, bound to the session
      id), so a value copied to another session's key does not open.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any, List, Optional

import structlog

from motet.core.distributed.tenant_keys import product_key
from motet.core.security.platform_seal import SealedValueUnreadable, open_sealed, seal
from motet.core.security.record_errors import unreadable_record

logger = structlog.get_logger(__name__)

HANDLE_PREFIX = "mr_"
REFRESH_TOKEN_PURPOSE = "auth.refresh_token"
# The handle a rotation replaced still renews for this long: the answer
# carrying its successor may have been lost on the way back.
REUSE_GRACE_SECONDS = 10
LOCK_SECONDS = 15


class SignInEnded(Exception):
    """The handle names no live session: unknown, malformed, expired or signed out."""


class SignInReused(Exception):
    """A replaced handle was presented: the sign-in is ended.

    ``idp_refresh_tokens`` are the identity provider's refresh tokens of
    the ended sessions, for the caller to end there too.
    """

    def __init__(self, principal_id: str, idp_refresh_tokens: List[str]) -> None:
        super().__init__("refresh handle reused")
        self.principal_id = principal_id
        self.idp_refresh_tokens = idp_refresh_tokens


@dataclass(frozen=True)
class Claim:
    """A handle that may renew its session, and what the session holds."""

    session: str
    principal_id: str
    session_id: Optional[str]
    idp_refresh_token: str


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _session_key(session: str) -> str:
    return product_key(f"auth:sign_in:{session}")


def _person_key(principal_id: str, session_id: Optional[str]) -> str:
    return product_key(f"auth:sign_ins:{principal_id}:{session_id or '-'}")


def _lock_key(session: str) -> str:
    return product_key(f"auth:sign_in_lock:{session}")


def _handle(session: str, secret: str) -> str:
    return f"{HANDLE_PREFIX}{session}.{secret}"


def parse_handle(handle: Optional[str]) -> Optional[tuple[str, str]]:
    """(session, secret) of a well-formed handle, else None."""
    if not handle or not handle.startswith(HANDLE_PREFIX):
        return None
    session, _, secret = handle[len(HANDLE_PREFIX):].partition(".")
    if len(session) != 32 or not all(c in "0123456789abcdef" for c in session) or len(secret) < 32:
        return None
    return session, secret


def _write(redis: Any, session: str, record: dict, ttl_seconds: int) -> None:
    pipe = redis.pipeline(transaction=True)
    pipe.setex(_session_key(session), ttl_seconds, json.dumps(record))
    person = _person_key(record["principal_id"], record.get("session_id"))
    pipe.sadd(person, session)
    pipe.expire(person, ttl_seconds)
    pipe.execute()


def start(redis: Any, principal_id: str, session_id: Optional[str], idp_refresh_token: str,
          *, ttl_seconds: int) -> str:
    """A new sign-in session for ``principal_id``; returns its first handle."""
    if ttl_seconds <= 0:
        raise ValueError("a sign-in session needs a positive lifetime")
    session = secrets.token_hex(16)
    secret = secrets.token_urlsafe(32)
    record = {
        "principal_id": principal_id,
        "session_id": session_id or "",
        "refresh_token": seal(idp_refresh_token, purpose=REFRESH_TOKEN_PURPOSE, binding=session),
        "current": _sha256(secret),
        "previous": "",
        "rotated_at": time.time(),
    }
    _write(redis, session, record, ttl_seconds)
    logger.info("sign_in_session_started", principal_id=principal_id[:8] + "...")
    return _handle(session, secret)


def _read(redis: Any, session: str) -> Optional[dict]:
    raw = redis.get(_session_key(session))
    if raw is None:
        return None
    try:
        record = json.loads(_text(raw))
    except ValueError as exc:
        raise unreadable_record("sign_in_session", f"auth:sign_in:{session[:8]}...", None,
                                SealedValueUnreadable("the stored session is not JSON")) from exc
    if not isinstance(record, dict) or not record.get("principal_id"):
        raise unreadable_record("sign_in_session", f"auth:sign_in:{session[:8]}...", None,
                                SealedValueUnreadable("the stored session names no person"))
    return record


def _open(record: dict, session: str) -> str:
    try:
        return open_sealed(str(record.get("refresh_token") or ""), purpose=REFRESH_TOKEN_PURPOSE, binding=session)
    except SealedValueUnreadable as exc:
        raise unreadable_record("sign_in_session", f"auth:sign_in:{session[:8]}...", None, exc) from exc


def lock(redis: Any, session: str) -> Optional[str]:
    """Take the session's renewal lock; its token, or None when another renewal holds it."""
    token = secrets.token_hex(8)
    return token if redis.set(_lock_key(session), token, nx=True, ex=LOCK_SECONDS) else None


def unlock(redis: Any, session: str, token: str) -> None:
    """Release the renewal lock if it is still ``token``'s."""
    key = _lock_key(session)
    if _text(redis.get(key) or "") == token:
        redis.delete(key)


def session_of(handle: Optional[str]) -> Optional[str]:
    """The session a handle names (for its lock), or None for a malformed one."""
    parsed = parse_handle(handle)
    return parsed[0] if parsed else None


def claim(redis: Any, handle: Optional[str], *, now: Optional[float] = None) -> Claim:
    """The session ``handle`` may renew.

    Raises ``SignInEnded`` for a handle that names no live session and
    ``SignInReused`` (after ending the identity-provider sign-in's every
    session) for one that was replaced. A stored session that does not
    open raises ``RecordUnreadable``.
    """
    parsed = parse_handle(handle)
    if not parsed:
        raise SignInEnded("malformed refresh handle")
    session, secret = parsed
    record = _read(redis, session)
    if record is None:
        raise SignInEnded("no such sign-in session")
    presented = _sha256(secret)
    moment = time.time() if now is None else now
    if secrets.compare_digest(presented, str(record.get("current") or "")):
        pass
    elif (record.get("previous") and secrets.compare_digest(presented, str(record["previous"]))
          and moment - float(record.get("rotated_at") or 0) <= REUSE_GRACE_SECONDS):
        logger.info("sign_in_session_previous_handle_in_grace", principal_id=record["principal_id"][:8] + "...")
    else:
        principal_id = str(record["principal_id"])
        logger.warning("sign_in_session_handle_reused", principal_id=principal_id[:8] + "...")
        ended = end_person_session(redis, principal_id, record.get("session_id") or None)
        raise SignInReused(principal_id, ended)
    return Claim(
        session=session,
        principal_id=str(record["principal_id"]),
        session_id=str(record.get("session_id") or "") or None,
        idp_refresh_token=_open(record, session),
    )


def rotate(redis: Any, claim_: Claim, idp_refresh_token: str, *, ttl_seconds: int) -> str:
    """Store the renewed refresh token and a new handle; returns the handle. The presented one becomes the previous."""
    record = _read(redis, claim_.session)
    if record is None:
        raise SignInEnded("the sign-in session ended during the renewal")
    secret = secrets.token_urlsafe(32)
    record.update({
        "refresh_token": seal(idp_refresh_token, purpose=REFRESH_TOKEN_PURPOSE, binding=claim_.session),
        "previous": record.get("current") or "",
        "current": _sha256(secret),
        "rotated_at": time.time(),
    })
    _write(redis, claim_.session, record, ttl_seconds)
    return _handle(claim_.session, secret)


def end(redis: Any, session: str) -> None:
    """End one session (the identity provider refused its refresh token)."""
    record = _read_quietly(redis, session)
    redis.delete(_session_key(session))
    if record:
        redis.srem(_person_key(record["principal_id"], record.get("session_id") or None), session)


def end_all(redis: Any) -> int:
    """End every sign-in session of every person here; how many there were.

    For a replaced master key, which sealed their refresh tokens. The
    identity provider's own sessions are the caller's to end.
    """
    ended = sum(int(redis.delete(key)) for key in redis.scan_iter(match=_session_key("*"), count=500))
    for key in redis.scan_iter(match=_person_key("*", "*"), count=500):
        redis.delete(key)
    return ended


def _read_quietly(redis: Any, session: str) -> Optional[dict]:
    try:
        return _read(redis, session)
    except Exception as exc:  # an unreadable record is ended all the same
        logger.warning("sign_in_session_unreadable_on_end", session=session[:8] + "...", error=str(exc))
        return None


def end_person_session(redis: Any, principal_id: str, session_id: Optional[str]) -> List[str]:
    """End every session of one identity-provider sign-in; returns their refresh tokens (for the provider)."""
    person = _person_key(principal_id, session_id)
    sessions = sorted(_text(s) for s in (redis.smembers(person) or set()))
    tokens: List[str] = []
    for session in sessions:
        record = _read_quietly(redis, session)
        if record and record.get("principal_id") == principal_id:
            try:
                tokens.append(_open(record, session))
            except Exception as exc:
                logger.warning("sign_in_session_token_unreadable_on_end", session=session[:8] + "...",
                               error=str(exc))
        redis.delete(_session_key(session))
    redis.delete(person)
    return tokens


def _glob_literal(value: str) -> str:
    """``value`` as a literal in a key pattern: each character a pattern reads specially goes in a class of its own."""
    return "".join({"*": "[*]", "?": "[?]", "[": "[[]", "\\": "[\\\\]"}.get(ch, ch) for ch in value)


def end_person(redis: Any, principal_id: str) -> List[str]:
    """End every sign-in session of one person, on every device; returns their refresh tokens (for the provider)."""
    tokens: List[str] = []
    prefix = _person_key(principal_id, "")[:-1]  # the person's keys, whatever the identity-provider session
    for key in sorted({_text(k) for k in redis.scan_iter(match=_glob_literal(prefix) + "*", count=500)}):
        owners = {(record or {}).get("principal_id")
                  for record in (_read_quietly(redis, _text(s)) for s in (redis.smembers(key) or set()))}
        if owners != {principal_id}:
            continue  # another person's key that begins the same way, or one with no session left to read
        tokens.extend(end_person_session(redis, principal_id, key[len(prefix):]))
    logger.info("sign_in_sessions_ended_for_person", principal_id=principal_id[:8] + "...", sessions=len(tokens))
    return tokens


__all__ = [
    "Claim",
    "HANDLE_PREFIX",
    "REFRESH_TOKEN_PURPOSE",
    "REUSE_GRACE_SECONDS",
    "SignInEnded",
    "SignInReused",
    "claim",
    "end",
    "end_all",
    "end_person",
    "end_person_session",
    "lock",
    "parse_handle",
    "rotate",
    "session_of",
    "start",
    "unlock",
]
