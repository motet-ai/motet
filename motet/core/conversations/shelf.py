"""
Motet - Conversations: shelved conversations, as a seat sees them

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    A conversation with no turn for ``shelve_days()`` days (30 unless
    ``MOTET_CONVERSATION_SHELVE_DAYS`` says otherwise; 0 never shelves) is
    shelved by the platform: its transcript rows, tool calls, exchanges and
    their vectors leave the tenant's Valkey and stay in Postgres
    (``records.kv``). Its record, its search summary and the person's facts
    stay. Two keys say where a conversation stands:

    - ``conv:shelved:{project}:{conversation}``: the conversation is
      shelved (logged, so a rebuilt Valkey knows it too);
    - ``conv:active:{project}:{conversation}``: a turn ran in it within the
      shelving period (expires after it; never logged).

    A turn sets its active key and reads the shelved key in one
    transaction (``registry.get_conversation_for_turn_sync``), and the
    shelving job sets the shelved key and reads the active key in one, so
    a turn either stops the shelving or sees it and puts the conversation
    back first (``unshelve``), waiting on the same lock. Reading a shelved
    conversation's pages (``read_shelved_page``), searching inside it
    (``search_shelved``) and the detailed search over all of a person's
    shelved exchanges (``search_older``) ask the platform, which reads
    Postgres and returns the rows sealed; the seat opens them. A detailed
    search holds a place (``older_search_slot``): one at a time per person,
    four per organization, thirty a person an hour.

Dependencies:
    - motet.core.workers.platform_request: ``ask_platform`` (seats cannot reach Postgres)
    - motet.core.commands.builtin.conversation_shelf: the platform commands
    - motet.core.distributed.tenant_keys: ``tenant_key``

Usage:
    from motet.core.conversations import shelf
    if shelf.is_shelved(redis, "acme", "default", conversation_id):
        rows, more = shelf.read_shelved_page("acme", "default", conversation_id, before=None, count=50)

Notes:
    - The platform's side (Postgres reads, the shelving job, the restore)
      is ``motet.core.records.conversation_shelf``.
"""

from __future__ import annotations

import base64
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from motet.core.distributed.tenant_keys import tenant_key
from motet.core.utils.env import env_int

SHELVE_DAYS_ENV = "MOTET_CONVERSATION_SHELVE_DAYS"
DEFAULT_SHELVE_DAYS = 30
# How long a turn waits for the platform to put its conversation back (the lock included).
UNSHELVE_TIMEOUT_SECONDS = 60

# The detailed search: at most this many at once per person and per organization, and this many a person an hour.
OLDER_PER_PERSON = 1
OLDER_PER_ORGANIZATION = 4
OLDER_PER_PERSON_HOUR = 30
# How long the platform has for one (its command's timeout), and how long a running search holds its place.
OLDER_TIMEOUT_SECONDS = 60
OLDER_SLOT_SECONDS = 90


def shelve_days() -> int:
    """Days without a turn before a conversation is shelved; 0 never shelves."""
    return max(0, env_int(SHELVE_DAYS_ENV, DEFAULT_SHELVE_DAYS))


def active_seconds() -> int:
    """How long a turn's active key lives: the shelving period (a day at least, so it is never zero)."""
    return max(1, shelve_days() or DEFAULT_SHELVE_DAYS) * 86400


def shelved_logical(project_id: str, conversation_id: str) -> str:
    return f"conv:shelved:{project_id}:{conversation_id}"


def active_logical(project_id: str, conversation_id: str) -> str:
    return f"conv:active:{project_id}:{conversation_id}"


def enter_turn(redis: Any, tenant_id: str, project_id: str, conversation_id: str) -> bool:
    """A turn starts in the conversation: set its active key and read its shelved key, in one transaction. True
    when it is shelved (the turn puts it back first)."""
    pipe = redis.pipeline()
    pipe.set(tenant_key(tenant_id, active_logical(project_id, conversation_id)), "1", ex=active_seconds())
    pipe.exists(tenant_key(tenant_id, shelved_logical(project_id, conversation_id)))
    return bool(pipe.execute()[-1])


def open_for_turn(tenant_id: str, project_id: str, principal_id: Optional[str], conversation_id: str,
                  *, redis: Any = None) -> bool:
    """Before a turn reads its conversation: mark it in use, and put it back when it is shelved. True when it was
    put back."""
    if redis is None:
        from motet.core.distributed.redis_manager import get_portal_redis_client

        redis = get_portal_redis_client("conversation_shelf")
    if not enter_turn(redis, tenant_id, project_id, conversation_id):
        return False
    unshelve(tenant_id, project_id, principal_id, conversation_id)
    return True


def is_shelved(redis: Any, tenant_id: str, project_id: str, conversation_id: str) -> bool:
    return bool(redis.exists(tenant_key(tenant_id, shelved_logical(project_id, conversation_id))))


def shelved_among(redis: Any, tenant_id: str, project_id: str, conversation_ids: Sequence[str]) -> List[str]:
    """Which of ``conversation_ids`` are shelved (one round trip)."""
    ids = [c for c in dict.fromkeys(conversation_ids) if c]
    if not ids:
        return []
    pipe = redis.pipeline(transaction=False)
    for cid in ids:
        pipe.exists(tenant_key(tenant_id, shelved_logical(project_id, cid)))
    return [cid for cid, here in zip(ids, pipe.execute()) if here]


def unshelve(tenant_id: str, project_id: str, principal_id: Optional[str], conversation_id: str) -> Dict[str, Any]:
    """Ask the platform to put the conversation back into Valkey; returns its counts (raises when it cannot)."""
    from motet.core.commands.builtin.conversation_shelf import conversation_unshelve
    from motet.core.commands.command_data_classes import ConversationShelfData
    from motet.core.workers.platform_request import ask_platform

    return ask_platform(conversation_unshelve, ConversationShelfData(conversation_id=conversation_id),
                        tenant_id=tenant_id, project_id=project_id, principal_id=principal_id,
                        timeout_seconds=UNSHELVE_TIMEOUT_SECONDS)


def _rows(answer: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """The platform's sealed rows as (logical key, the hash as Valkey held it)."""
    out: List[Tuple[str, Dict[str, Any]]] = []
    for row in answer.get("rows") or []:
        mapping: Dict[str, Any] = dict(row.get("value") or {})
        for name in [n for n in str(row.get("b64") or "").split(",") if n]:
            if name in mapping:
                mapping[name] = base64.b64decode(mapping[name])
        out.append((str(row["key"]), mapping))
    return out


def read_shelved_page(tenant_id: str, project_id: str, conversation_id: str, *, before: Optional[int], count: int,
                      principal_id: Optional[str] = None) -> Tuple[List[Tuple[str, Dict[str, Any]]], bool]:
    """A shelved conversation's newest ``count`` transcript rows below sequence ``before``, sealed, oldest first,
    and whether older rows remain."""
    from motet.core.commands.builtin.conversation_shelf import conversation_shelf_page
    from motet.core.commands.command_data_classes import ConversationShelfPageData
    from motet.core.workers.platform_request import ask_platform

    answer = ask_platform(conversation_shelf_page,
                          ConversationShelfPageData(conversation_id=conversation_id, before=before, count=count),
                          tenant_id=tenant_id, project_id=project_id, principal_id=principal_id)
    return _rows(answer), bool(answer.get("more"))


def search_shelved(tenant_id: str, project_id: str, conversation_ids: Sequence[str], query_vector: bytes, *,
                   per_conversation: int, principal_id: Optional[str] = None
                   ) -> List[Tuple[str, Dict[str, Any], float]]:
    """The exchanges of shelved conversations nearest ``query_vector`` (the stored form, float32 bytes): the best
    ``per_conversation`` of each, sealed, with their cosine similarity."""
    from motet.core.commands.builtin.conversation_shelf import conversation_shelf_search
    from motet.core.commands.command_data_classes import ConversationShelfSearchData

    from motet.core.workers.platform_request import ask_platform

    answer = ask_platform(conversation_shelf_search, ConversationShelfSearchData(
        conversation_ids=list(conversation_ids), query_vector=base64.b64encode(query_vector).decode("ascii"),
        per_conversation=per_conversation), tenant_id=tenant_id, project_id=project_id, principal_id=principal_id)
    scores = [float(s) for s in answer.get("similarities") or []]
    return [(key, mapping, score) for (key, mapping), score in zip(_rows(answer), scores)]


class OlderSearchRefused(Exception):
    """A detailed search over a limit: ``reason`` is ``person`` (one already running), ``organization`` (four
    running) or ``hourly`` (thirty this hour)."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"detailed search refused: {reason}")
        self.reason = reason


def _older_running_key(tenant_id: str) -> str:
    return tenant_key(tenant_id, "conv:older_search:running")


def _older_hour_key(tenant_id: str, principal_id: str, now: float) -> str:
    return tenant_key(tenant_id, f"conv:older_search:hour:{principal_id}:{int(now // 3600)}")


@contextmanager
def older_search_slot(redis: Any, tenant_id: str, principal_id: str, *, now: Optional[float] = None) -> Iterator[None]:
    """A place for one detailed search of ``principal_id``, held while it runs; raises ``OlderSearchRefused`` over
    a limit. Places live in the tenant's Valkey (``conv:older_search:running``, a sorted set of places by the time
    each lapses, so a seat that dies frees its place after ``OLDER_SLOT_SECONDS``) with a count per person and
    hour."""
    moment = time.time() if now is None else now
    running = _older_running_key(tenant_id)
    hour = _older_hour_key(tenant_id, principal_id, moment)
    place = f"{uuid.uuid4().hex}|{principal_id}"
    pipe = redis.pipeline()
    pipe.zremrangebyscore(running, "-inf", moment)
    pipe.zadd(running, {place: moment + OLDER_SLOT_SECONDS})
    pipe.expire(running, OLDER_SLOT_SECONDS)
    pipe.zrange(running, 0, -1)
    pipe.incr(hour)
    pipe.expire(hour, 3700)
    replies = pipe.execute()
    places = [str(m.decode("utf-8") if isinstance(m, bytes) else m) for m in replies[3] or []]
    mine = sum(1 for m in places if m.partition("|")[2] == principal_id)
    reason = ("hourly" if int(replies[4]) > OLDER_PER_PERSON_HOUR else "person" if mine > OLDER_PER_PERSON
              else "organization" if len(places) > OLDER_PER_ORGANIZATION else "")
    if reason:
        undo = redis.pipeline()
        undo.zrem(running, place)
        undo.decr(hour)
        undo.execute()
        raise OlderSearchRefused(reason)
    try:
        yield
    finally:
        redis.zrem(running, place)


def any_shelved(redis: Any, tenant_id: str, project_id: str, principal_id: str, *,
                now: Optional[float] = None) -> bool:
    """Whether any of the person's conversations in the project is shelved: those with no turn for the shelving
    period, checked a few hundred at a time until one is."""
    from motet.core.conversations.registry import conversation_times

    days = shelve_days()
    cutoff = (time.time() if now is None else now) - days * 86400 if days else None
    idle = [cid for cid, updated in conversation_times(project_id, tenant_id, principal_id).items()
            if cutoff is None or updated <= cutoff]
    for start in range(0, len(idle), 200):
        if shelved_among(redis, tenant_id, project_id, idle[start:start + 200]):
            return True
    return False


def search_older(tenant_id: str, project_id: str, principal_id: str, query_vector: bytes, *, limit: int,
                 at_from: Optional[float] = None, at_to: Optional[float] = None
                 ) -> Tuple[List[Tuple[str, Dict[str, Any], float]], Dict[str, Any]]:
    """The detailed search: the exchanges of the person's shelved conversations nearest ``query_vector`` (the
    stored form), sealed, with their cosine similarity, and what the platform read (``scanned``, ``skipped``,
    ``capped``)."""
    from motet.core.commands.builtin.conversation_shelf import conversation_older_search
    from motet.core.commands.command_data_classes import ConversationOlderSearchData
    from motet.core.workers.platform_request import ask_platform

    answer = ask_platform(conversation_older_search, ConversationOlderSearchData(
        query_vector=base64.b64encode(query_vector).decode("ascii"), limit=limit, at_from=at_from, at_to=at_to),
        tenant_id=tenant_id, project_id=project_id, principal_id=principal_id, timeout_seconds=OLDER_TIMEOUT_SECONDS)
    scores = [float(s) for s in answer.get("similarities") or []]
    info = {name: answer.get(name) for name in ("conversations", "scanned", "skipped", "capped")}
    return [(key, mapping, score) for (key, mapping), score in zip(_rows(answer), scores)], info


__all__ = [
    "DEFAULT_SHELVE_DAYS", "OLDER_PER_ORGANIZATION", "OLDER_PER_PERSON", "OLDER_PER_PERSON_HOUR", "SHELVE_DAYS_ENV",
    "OlderSearchRefused", "active_logical", "active_seconds", "any_shelved", "enter_turn", "is_shelved",
    "older_search_slot", "open_for_turn", "read_shelved_page", "search_older", "search_shelved", "shelve_days",
    "shelved_among", "shelved_logical", "unshelve",
]
