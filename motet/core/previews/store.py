"""
Motet - Preview store: a workspace preview's record, its tokens and the relay's announcement

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-06

Description:
    A preview opens one managed process's port in a conversation workspace
    to the person who owns the conversation, on its own origin
    (``p-<id>.<preview domain>``) served by the preview relay. This module
    is every record a preview keeps in Valkey, for the tool and the API
    (which write them) and for the relay (which reads them):

    - **The record** ``{T}:previews:rec:<id>`` (JSON): the conversation and
      its owner, the process and port, ``state`` (``open`` or ``ended``,
      with ``ended_reason``), ``live`` (the relay holds the workspace's
      dial-in), ``last_request_at``, and the hash of the dial token. An
      open record not used for ``PREVIEW_IDLE_S`` ends ``expired`` when it
      is next read. An ended record is kept ``ENDED_KEEP_S``, so a link
      still says why it ended. ``{T}:previews:conversation:<id>`` lists a
      conversation's previews.
    - **The dial token**, minted with the record and handed to the
      workspace's link server: it opens the relay's workspace side for that
      one preview, and only while the record is open.
    - **A ticket**, ``{T}:previews:ticket:<hash>``: a one-time token for
      one principal and one preview, spent by the relay within
      ``TICKET_TTL_S``. The API mints one for the conversation's owner, the
      tool one for the turn's principal (the agent's browser).
    - **A session**, ``motet:preview_session:<hash>``: what the relay
      swaps a ticket for. Its cookie lives on that preview's name alone and
      is valid ``SESSION_TTL_S`` from the last request (sliding). Seats
      never reach these keys.
    - **The relay's announcement**, ``platform:preview_relay`` (a hash):
      the preview base URL and the address workspaces dial. The relay
      writes it when it starts, with a copy in every tenant
      (``{tenant}:platform_catalog:preview_relay``, which a tenant's seat
      reads); a stack with no relay has none and opens no preview.

    Tokens are ``<tenant>.<secret>``: the relay is shared by every tenant
    and finds the record under the tenant the token names, then checks the
    secret's hash there. Only hashes are stored.

Dependencies:
    - motet.core.distributed.redis_manager: the portal-aware client
    - motet.core.distributed.tenant_keys: ``tenant_key``, ``product_key``

Usage:
    from motet.core.previews.store import PreviewStore

    store = PreviewStore()
    record, dial_token = store.create(tenant_id="acme", project_id="p1", conversation_id="c1",
                                      owner_id="u1", process="web", port=5173)
    ticket = store.mint_ticket("acme", record.id, "u1")
    store.end("acme", record.id, "closed")

Notes:
    - ``end`` keeps the first reason: a preview closed and then reset says
      ``closed``.
    - Every reader applies the expiry, so the relay, the API and the tool
      agree on whether a preview is open.
    - Each method on a preview's records or tickets runs as that preview's
      tenant's work (``tenant_valkey_sleep.waking``): it wakes that tenant's
      sleeping Valkey and no other's, so the relay, whose requests come for
      any tenant, wakes only the one each request is for.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

import structlog

logger = structlog.get_logger(__name__)

RECORD_LOGICAL = "previews:rec:"
CONVERSATION_LOGICAL = "previews:conversation:"
TICKET_LOGICAL = "previews:ticket:"
SESSION_LOGICAL = "preview_session:"
RELAY_KEY = "platform:preview_relay"

OPEN = "open"
ENDED = "ended"
# Why a preview ended, in the words its page and the person's list use.
ENDED_REASONS: Dict[str, str] = {
    "closed": "it was closed",
    "process_stopped": "the process it showed stopped",
    "reset": "the workspace was reset",
    "conversation_deleted": "the conversation was deleted",
    "expired": "it was not used for a day",
}
# An open preview not used this long ends; an ended record is kept this long; a conversation keeps this many.
PREVIEW_IDLE_S = 86400
ENDED_KEEP_S = 86400
MAX_OPEN_PER_CONVERSATION = 8
TICKET_TTL_S = 120
SESSION_TTL_S = 3600
ID_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"
ID_LENGTH = 16


class PreviewRefused(ValueError):
    """A preview action that cannot be done; the message is the cause."""


@dataclass
class PreviewRecord:
    """One preview: what it shows, whose it is, and whether it is open."""

    id: str
    tenant_id: str
    project_id: str
    conversation_id: str
    owner_id: str
    process: str
    port: int
    state: str = OPEN
    ended_reason: str = ""
    created_at: float = 0.0
    ended_at: float = 0.0
    last_request_at: float = 0.0
    live: bool = False
    dial_token_hash: str = field(default="", repr=False)

    @property
    def is_open(self) -> bool:
        return self.state == OPEN

    def expires_at(self) -> float:
        return max(self.created_at, self.last_request_at) + PREVIEW_IDLE_S

    def public(self, base_url: str = "") -> Dict[str, Any]:
        """The record as the tool, the API and the person read it: no token hash."""
        out = {k: v for k, v in asdict(self).items() if k != "dial_token_hash"}
        out["url"] = preview_url(base_url, self.id) if base_url else ""
        out["ended_because"] = ENDED_REASONS.get(self.ended_reason, self.ended_reason) if self.ended_reason else ""
        return out

    @classmethod
    def from_json(cls, raw: Any) -> "PreviewRecord":
        data = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)


@dataclass(frozen=True)
class RelaySettings:
    """Where the stack's preview relay serves previews and where workspaces dial it."""

    base_url: str
    dial: str


@dataclass(frozen=True)
class Grant:
    """Who a ticket or a session is for."""

    tenant_id: str
    preview_id: str
    principal_id: str


def new_id() -> str:
    return "".join(secrets.choice(ID_ALPHABET) for _ in range(ID_LENGTH))


def valid_id(value: str) -> bool:
    return len(value) == ID_LENGTH and set(value) <= set(ID_ALPHABET)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _token(tenant_id: str) -> Tuple[str, str]:
    """A ``<tenant>.<secret>`` token and its secret's hash."""
    secret = base64.urlsafe_b64encode(secrets.token_bytes(24)).decode("ascii").rstrip("=")
    return f"{tenant_id}.{secret}", _hash(secret)


def split_token(token: str) -> Optional[Tuple[str, str]]:
    """``(tenant, secret hash)`` of a token, or None for one that is not ``<tenant>.<secret>``."""
    tenant, dot, secret = (token or "").rpartition(".")
    if not dot or not tenant or len(secret) < 16:
        return None
    return tenant, _hash(secret)


def preview_url(base_url: str, preview_id: str, path: str = "/") -> str:
    """``scheme://p-<id>.<base host>[:port]<path>`` for a base URL such as ``https://preview.example``."""
    parts = urlsplit(base_url)
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://p-{preview_id}.{parts.hostname}{port}{path}"


def preview_id_of_host(host: str, base_url: str) -> Optional[str]:
    """The preview id a ``Host`` header names under the base URL's host, or None."""
    name = (host or "").strip().lower().partition(":")[0]
    suffix = "." + (urlsplit(base_url).hostname or "")
    if not name.startswith("p-") or not name.endswith(suffix):
        return None
    candidate = name[2:-len(suffix)]
    return candidate if valid_id(candidate) else None


def _tenant_work(method: Callable[..., Any]) -> Callable[..., Any]:
    """Run a store method as its tenant's work (``tenant_valkey_sleep.waking``): it wakes that tenant's Valkey only.

    The tenant is the method's ``tenant_id`` (its first argument or keyword).
    A preview request, a dial or a session read is the preview's tenant's
    use, whichever process serves it (the preview relay, the API).
    """
    @functools.wraps(method)
    def run(self: Any, *args: Any, **kwargs: Any) -> Any:
        from motet.core.distributed.tenant_valkey_sleep import waking

        with waking(kwargs.get("tenant_id") or (args[0] if args else "")):
            return method(self, *args, **kwargs)

    return run


class PreviewStore:
    """The preview records, tokens and sessions in Valkey."""

    def __init__(self, client: Any = None) -> None:
        self._client = client

    @property
    def redis(self) -> Any:
        if self._client is None:
            from motet.core.distributed.redis_manager import get_portal_redis_client

            self._client = get_portal_redis_client("previews")
        return self._client

    # --- keys ---

    @staticmethod
    def _key(tenant_id: str, logical: str) -> str:
        from motet.core.distributed.tenant_keys import tenant_key

        return tenant_key(tenant_id, logical)

    def _record_key(self, tenant_id: str, preview_id: str) -> str:
        return self._key(tenant_id, RECORD_LOGICAL + preview_id)

    def _conversation_key(self, tenant_id: str, conversation_id: str) -> str:
        return self._key(tenant_id, CONVERSATION_LOGICAL + conversation_id)

    @staticmethod
    def _session_key(secret_hash: str) -> str:
        from motet.core.distributed.tenant_keys import product_key

        return product_key(SESSION_LOGICAL + secret_hash)

    # --- records ---

    def _save(self, record: PreviewRecord) -> None:
        ttl = None if record.is_open else ENDED_KEEP_S
        self.redis.set(self._record_key(record.tenant_id, record.id), json.dumps(asdict(record)), ex=ttl)

    @_tenant_work
    def create(
        self, *, tenant_id: str, project_id: str, conversation_id: str, owner_id: str, process: str, port: int,
        now: Optional[float] = None,
    ) -> Tuple[PreviewRecord, str]:
        """A new open preview and its dial token (returned once, stored hashed)."""
        at = time.time() if now is None else float(now)
        open_now = [r for r in self.for_conversation(tenant_id, conversation_id, now=at) if r.is_open]
        if len(open_now) >= MAX_OPEN_PER_CONVERSATION:
            raise PreviewRefused(f"a conversation has at most {MAX_OPEN_PER_CONVERSATION} open previews; close one first")
        dial_token, dial_hash = _token(tenant_id)
        record = PreviewRecord(
            id=new_id(), tenant_id=tenant_id, project_id=project_id, conversation_id=conversation_id,
            owner_id=owner_id, process=process, port=int(port), created_at=at, dial_token_hash=dial_hash,
        )
        self._save(record)
        self.redis.sadd(self._conversation_key(tenant_id, conversation_id), record.id)
        logger.info("preview_opened", tenant_id=tenant_id, preview_id=record.id, conversation_id=conversation_id,
                    process=process, port=port)
        return record, dial_token

    @_tenant_work
    def discard(self, tenant_id: str, preview_id: str) -> None:
        """Forget a record the workspace refused to open."""
        record = self.get(tenant_id, preview_id)
        self.redis.delete(self._record_key(tenant_id, preview_id))
        if record is not None:
            self.redis.srem(self._conversation_key(tenant_id, record.conversation_id), preview_id)

    @_tenant_work
    def get(self, tenant_id: str, preview_id: str, *, now: Optional[float] = None) -> Optional[PreviewRecord]:
        """The record, its expiry applied (an open one past ``PREVIEW_IDLE_S`` ends ``expired``); None when gone."""
        if not valid_id(preview_id):
            return None
        raw = self.redis.get(self._record_key(tenant_id, preview_id))
        if raw is None:
            return None
        record = PreviewRecord.from_json(raw)
        at = time.time() if now is None else float(now)
        if record.is_open and at >= record.expires_at():
            record = self.end(tenant_id, preview_id, "expired", now=at) or record
        return record

    @_tenant_work
    def for_conversation(self, tenant_id: str, conversation_id: str, *, now: Optional[float] = None) -> List[PreviewRecord]:
        """The conversation's previews, open and recently ended, newest first; ids whose record went are dropped."""
        from motet.core.utils.redis_decode import redis_text

        key = self._conversation_key(tenant_id, conversation_id)
        found: List[PreviewRecord] = []
        for member in self.redis.smembers(key) or ():
            preview_id = redis_text(member)
            record = self.get(tenant_id, preview_id, now=now)
            if record is None:
                self.redis.srem(key, preview_id)
            else:
                found.append(record)
        return sorted(found, key=lambda r: r.created_at, reverse=True)

    @_tenant_work
    def end(self, tenant_id: str, preview_id: str, reason: str, *, now: Optional[float] = None) -> Optional[PreviewRecord]:
        """End an open preview with ``reason``; an ended one keeps its first reason. The record, or None when gone."""
        raw = self.redis.get(self._record_key(tenant_id, preview_id))
        if raw is None:
            return None
        record = PreviewRecord.from_json(raw)
        if not record.is_open:
            return record
        record.state, record.ended_reason, record.live = ENDED, reason, False
        record.ended_at = time.time() if now is None else float(now)
        self._save(record)
        logger.info("preview_ended", tenant_id=tenant_id, preview_id=preview_id, reason=reason,
                    conversation_id=record.conversation_id)
        return record

    @_tenant_work
    def end_for_conversations(self, tenant_id: str, conversation_ids: Iterable[str], reason: str) -> List[str]:
        """End every open preview of these conversations; the ids ended."""
        ended: List[str] = []
        for conversation_id in {str(c) for c in conversation_ids if c}:
            for record in self.for_conversation(tenant_id, conversation_id):
                if record.is_open and self.end(tenant_id, record.id, reason):
                    ended.append(record.id)
        return ended

    @_tenant_work
    def update(self, tenant_id: str, preview_id: str, **fields: Any) -> Optional[PreviewRecord]:
        """Set ``live`` or ``last_request_at`` on an open record (the relay's); None when it is gone or ended."""
        raw = self.redis.get(self._record_key(tenant_id, preview_id))
        if raw is None:
            return None
        record = PreviewRecord.from_json(raw)
        if not record.is_open:
            return None
        for name, value in fields.items():
            if name not in ("live", "last_request_at"):
                raise ValueError(f"a preview's {name} is not set this way")
            setattr(record, name, value)
        self._save(record)
        return record

    def verify_dial(self, token: str, preview_id: str) -> Optional[PreviewRecord]:
        """The open record a workspace's dial token opens, or None."""
        parts = split_token(token)
        if parts is None:
            return None
        tenant_id, secret_hash = parts
        record = self.get(tenant_id, preview_id)
        if record is None or not record.is_open or not hmac.compare_digest(record.dial_token_hash, secret_hash):
            return None
        return record

    # --- tickets and sessions ---

    @_tenant_work
    def mint_ticket(self, tenant_id: str, preview_id: str, principal_id: str) -> str:
        """A one-time token for ``principal_id`` to open ``preview_id``, spent within ``TICKET_TTL_S``."""
        token, secret_hash = _token(tenant_id)
        self.redis.set(self._key(tenant_id, TICKET_LOGICAL + secret_hash),
                       json.dumps({"preview_id": preview_id, "principal_id": principal_id}), ex=TICKET_TTL_S)
        return token

    def spend_ticket(self, token: str) -> Optional[Grant]:
        """Who a ticket was for, once: the first caller removes it; None for an unknown, spent or expired one."""
        parts = split_token(token)
        if parts is None:
            return None
        tenant_id, secret_hash = parts
        key = self._key(tenant_id, TICKET_LOGICAL + secret_hash)
        from motet.core.distributed.tenant_valkey_sleep import waking

        with waking(tenant_id):  # opening a preview is its tenant's use
            pipe = self.redis.pipeline(transaction=True)
            pipe.get(key)
            pipe.delete(key)
            raw, removed = pipe.execute()
        if raw is None or not removed:
            return None
        body = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
        return Grant(tenant_id, str(body.get("preview_id") or ""), str(body.get("principal_id") or ""))

    def open_session(self, grant: Grant) -> str:
        """A session for a spent ticket; its cookie value (stored hashed, valid ``SESSION_TTL_S`` from the last use)."""
        secret = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
        self.redis.set(self._session_key(_hash(secret)), json.dumps(asdict(grant)), ex=SESSION_TTL_S)
        return secret

    def session(self, cookie: str, *, refresh: bool = True) -> Optional[Grant]:
        """Who a session cookie is for, or None; ``refresh`` slides its life to ``SESSION_TTL_S`` from now."""
        if not cookie or len(cookie) < 32:
            return None
        key = self._session_key(_hash(cookie))
        raw = self.redis.get(key)
        if raw is None:
            return None
        if refresh:
            self.redis.expire(key, SESSION_TTL_S)
        body = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
        return Grant(str(body.get("tenant_id") or ""), str(body.get("preview_id") or ""),
                     str(body.get("principal_id") or ""))

    # --- the relay's announcement ---

    def announce_relay(self, settings: RelaySettings) -> None:
        """Where the relay serves and is dialed, on the platform and in every tenant's copy."""
        from motet.core.tenancy.platform_copies import copy_platform_keys

        self.redis.hset(RELAY_KEY, mapping={"base_url": settings.base_url, "dial": settings.dial})
        copy_platform_keys([RELAY_KEY], redis=self.redis)

    def withdraw_relay(self) -> None:
        """A relay that serves no previews (no public URL) says so: tools open none."""
        from motet.core.tenancy.platform_copies import copy_platform_keys

        self.redis.delete(RELAY_KEY)
        copy_platform_keys([RELAY_KEY], redis=self.redis)

    def relay(self) -> Optional[RelaySettings]:
        """Where the stack's relay serves and is dialed; None on a stack with no relay."""
        from motet.core.utils.redis_decode import redis_text

        from motet.core.tenancy.platform_copies import read_key

        values = {redis_text(k): redis_text(v) for k, v in (self.redis.hgetall(read_key(RELAY_KEY)) or {}).items()}
        if not values.get("base_url") or not values.get("dial"):
            return None
        return RelaySettings(base_url=values["base_url"], dial=values["dial"])


__all__ = [
    "ENDED", "ENDED_REASONS", "Grant", "MAX_OPEN_PER_CONVERSATION", "OPEN", "PREVIEW_IDLE_S", "PreviewRecord",
    "PreviewRefused", "PreviewStore", "RELAY_KEY", "RelaySettings", "SESSION_TTL_S", "TICKET_TTL_S", "new_id",
    "preview_id_of_host", "preview_url", "split_token", "valid_id",
]
