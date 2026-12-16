"""
Motet - Memory retention: transcript records and facts past their keep

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-15

Description:
    The platform worker's pass (``imf.memory.retention``, every six hours)
    deletes, in every awake tenant's projects, what the project's memory
    policy keeps for a period:

    - Transcript records older than ``search_retention_days`` (the platform
      default when unset). A transcript record is one turn of a
      conversation, the person's message and the agent's reply, copied
      from the transcript and indexed for conversation search (stored type
      ``exchange``); it is read only by the search tool. They go with
      their vectors through the memory store, so each delete is a
      change-log tombstone and a rebuild does not bring them back. The
      transcript and the conversation's summary stay. A shelved
      conversation's exchanges are not in Valkey: they are deleted from
      ``records.kv`` (``conversation_shelf.prune_shelved_exchanges``).
    - Memory facts older than ``retention_days`` (kept forever when unset),
      by the date they were stored, the same rule that keeps them out of a
      turn and out of extraction (``facts.within_retention``); a standing
      instruction is kept whatever its age. And, whatever the retention,
      every fact superseded ``SUPERSEDED_KEEP_DAYS`` (30) days ago or more
      (``valid_to``), the history a question about the past reads. They go
      through the memory manager's admin forget (``operator_forget``): with
      their vectors, term-index postings, the facts they superseded, and
      the summary sentences that state them. The platform worker runs no
      stack's memory manager: the pass builds one
      (``platform_memory_manager``) over the tenant stores and a vector
      index that deletes only (``valkey_vector_store.delete_only_store``),
      and forgets as the tenant's service principal.

    Each kind is a bounded batch per project per pass, so a backlog drains
    over a few passes without one long run.

Dependencies:
    - motet.core.memory.redis_store: ``RedisStore`` (the indexes, the sealed rows, the tombstone)
    - motet.core.memory.manager: ``MemoryManager.operator_forget`` for facts
    - motet.core.memory.policy: ``resolve_memory_policy`` for each project's two periods
    - motet.core.memory.valkey_vector_store: ``delete_only_store`` (vectors, on a worker with no embedding service)
    - motet.core.security.user_grant_dispatch: ``tenant_service_principal`` (whom the forget runs as)
    - motet.core.workers: ``global_invoker`` (a kept summary's re-index, on the tenant's worker)
    - motet.core.tenancy: the tenants and their projects, and which tenants are disabled

Usage:
    from motet.core.memory.retention import prune_memory_records
    vectors = delete_only_store()
    report = prune_memory_records(redis, ["acme"], manager=platform_memory_manager(binary_redis, vectors),
                                  vector_store=vectors)

Notes:
    - The organization's and the project's ``retention_days`` decide what
      is deleted; an agent's own value only narrows what that agent's turns
      read, since a fact serves every agent in the project.
    - Candidates come from an index scored by creation time (transcript
      records: ``idx:conversation``; facts: ``idx:facts``), oldest first;
      each is opened to keep only its kind. A row that does not open is
      left in place and counted ``unreadable``.
    - ``idx:conversation`` also holds rows the pass keeps (transcript turns,
      summaries), so the record pass reads at most
      ``READS_PER_PROJECT_PER_PASS`` rows and keeps the score of the last
      one in ``retention:conversation_cursor`` (under the project's memory
      prefix); the next pass starts after it, and the pass that reaches the
      newest row old enough drops it. The cursor is not in the change log:
      lost, the next pass starts at the oldest.
    - A tenant whose Valkey sleeps is left for the first pass after it
      wakes. A call with no memory manager fails a project that has
      facts to delete, loudly, rather than skip them.
    - A summary that keeps some sentences after a forget is indexed
      again by ``core.memory_vector_index`` on the tenant's worker (the
      platform has no embedding service). The forget records it in
      ``retention:reindex_pending`` (under the project's memory prefix)
      and the pass runs that set after the project's facts
      (``reindex_pending``): one that fails (the embedding server still
      starting after a deploy) stays for the next pass, and the project
      is counted failed. The forget's deletes stand either way.
    - ``retention_for(tenant_id, project_id)`` is injectable for tests; the
      default reads the memory policy.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import structlog

from motet.core.utils.redis_decode import redis_text

logger = structlog.get_logger(__name__)

#: Rows deleted per project per pass, of each kind; a backlog drains over passes.
PER_PROJECT_PER_PASS = 2000

#: Days a superseded fact is kept after it was replaced (for questions about the past), whatever the retention.
SUPERSEDED_KEEP_DAYS = 30

#: (transcript record days, fact days) for a project; None keeps that kind.
Periods = Tuple[Optional[int], Optional[int]]


def policy_retention(tenant_id: str, project_id: str) -> Periods:
    """The project's two periods from the memory policy (organization and project entries, not an agent's)."""
    from motet.core.memory.policy import resolve_memory_policy

    policy = resolve_memory_policy(tenant_id, project_id=project_id, agent_id=None)
    return policy.search_retention_days, policy.retention_days


def _project_ids(tenant_id: str) -> List[str]:
    from motet.core.tenancy.tenant_registry import TenantRegistry

    ids = [row.id for row in TenantRegistry().list_projects(tenant_id)]
    return sorted(set(ids) | {"default"})


def _store(redis: Any, tenant_id: str, project_id: str) -> Any:
    from motet.core.memory.redis_store import RedisStore

    return RedisStore(redis, project_id=project_id, tenant_id=tenant_id)


#: Rows read per project per pass looking for transcript records (rows it keeps included); the next pass goes on after them.
READS_PER_PROJECT_PER_PASS = 8000

#: The store key (under the project's memory prefix) holding the score of the last row the record pass read.
CURSOR_NAME = "retention:conversation_cursor"


def prune_project(redis: Any, tenant_id: str, project_id: str, *, days: int, now: float,
                  vector_store: Optional[Any] = None, store: Optional[Any] = None,
                  limit: int = PER_PROJECT_PER_PASS,
                  max_reads: int = READS_PER_PROJECT_PER_PASS) -> Dict[str, int]:
    """Delete the project's transcript records older than ``days``; how many rows were read, went, and did not open.

    The conversation index holds rows the pass keeps (transcript turns,
    summaries) next to the records. Rows older than the cutoff are read a
    page at a time oldest first, starting after the last row the previous
    pass read (``CURSOR_NAME``), until ``limit`` records are chosen or
    ``max_reads`` rows are read; the cursor is kept for the next pass, and
    dropped when a pass reaches the newest row old enough, so a later pass
    starts again at the oldest. Rows the pass keeps never hold up the
    records behind them.
    """
    from motet.core.memory.conversation_search import EXCHANGE_TYPE
    from motet.core.security.record_errors import RecordUnreadable

    mem = store or _store(redis, tenant_id, project_id)
    index_key = mem._index_key("conversation")
    cursor_key = f"{mem._prefix}{CURSOR_NAME}"
    cutoff = now - float(days) * 86400.0
    stored = redis.get(cursor_key)
    low = f"({redis_text(stored)}" if stored else "-inf"
    counts = {"candidates": 0, "deleted": 0, "unreadable": 0}
    doomed: List[str] = []
    reached_end = False
    last_score: Optional[float] = None
    while len(doomed) < limit and counts["candidates"] < max_reads:
        size = min(limit, max_reads - counts["candidates"])
        page = redis.zrangebyscore(index_key, low, cutoff, start=0, num=size, withscores=True) or []
        if not page and last_score is None and low != "-inf":
            low = "-inf"  # the last pass stopped at the newest row old enough: start again at the oldest
            continue
        for member, score in page:
            item_id = redis_text(member)
            last_score = float(score)
            counts["candidates"] += 1
            try:
                item = mem.get(item_id)
            except RecordUnreadable:
                counts["unreadable"] += 1
                continue
            if item is not None and item.type == EXCHANGE_TYPE:
                doomed.append(item_id)
                if len(doomed) >= limit:
                    break
        else:
            if len(page) < size:
                reached_end = True
                break
        # Rows tied with the last score read wait for the next round from the oldest; none is lost.
        low = f"({last_score!r}"
    if reached_end:
        redis.delete(cursor_key)
    elif last_score is not None:
        redis.set(cursor_key, repr(last_score))
    if not doomed:
        return counts
    if vector_store is not None:
        vector_store.delete_ids(doomed, tenant_id=tenant_id, project_id=project_id)
    for item_id in doomed:
        if mem.delete(item_id):
            counts["deleted"] += 1
    logger.info("memory_transcript_records_pruned", tenant_id=tenant_id, project_id=project_id, days=days, **counts)
    return counts


def _expired(item: Any, days: Optional[int], moment: datetime) -> bool:
    """Whether a fact row goes: past the project's retention (standing instructions aside), or superseded
    ``SUPERSEDED_KEEP_DAYS`` ago or more."""
    from motet.core.memory.facts import within_retention

    record = item.fact
    if record.superseded_by and record.valid_to is not None:
        if record.valid_to <= moment - timedelta(days=SUPERSEDED_KEEP_DAYS):
            return True
    return not within_retention(item, days, now=moment)


def prune_project_facts(redis: Any, tenant_id: str, project_id: str, *, days: Optional[int], now: float,
                        forget: Callable[[List[str]], int], store: Optional[Any] = None,
                        limit: int = PER_PROJECT_PER_PASS) -> Dict[str, int]:
    """Delete the project's facts stored more than ``days`` ago (standing instructions aside; None keeps them) and
    every fact superseded ``SUPERSEDED_KEEP_DAYS`` ago or more.

    Candidates are the facts stored before the earlier of the two cutoffs,
    read a page at a time oldest first until ``limit`` are chosen, so facts
    that stay never hold up the ones behind them. ``forget(ids)`` deletes
    them (the manager's admin forget) and answers how many rows went, the
    superseded facts it cascades to included. Raises when it does: the pass
    counts the project failed and the rest goes on.
    """
    from motet.core.memory.constants import FACTS_INDEX
    from motet.core.security.record_errors import RecordUnreadable

    mem = store or _store(redis, tenant_id, project_id)
    keep_days = min(int(days), SUPERSEDED_KEEP_DAYS) if days else SUPERSEDED_KEEP_DAYS
    index_key = f"{mem._prefix}{FACTS_INDEX}"
    cutoff = now - float(keep_days) * 86400.0
    moment = datetime.fromtimestamp(now, tz=timezone.utc)
    counts = {"candidates": 0, "deleted": 0, "unreadable": 0, "kept": 0}
    doomed: List[str] = []
    offset = 0
    while len(doomed) < limit:
        page = [redis_text(m) for m in
                (redis.zrangebyscore(index_key, "-inf", cutoff, start=offset, num=limit) or [])]
        if not page:
            break
        offset += len(page)
        counts["candidates"] += len(page)
        for item_id in page:
            try:
                item = mem.get(item_id)
            except RecordUnreadable:
                counts["unreadable"] += 1
                continue
            if item is None or item.fact is None:
                continue
            if not _expired(item, days, moment):
                counts["kept"] += 1
                continue
            doomed.append(item_id)
            if len(doomed) >= limit:
                break
    if doomed:
        counts["deleted"] = int(forget(doomed))
        logger.info("memory_facts_pruned", tenant_id=tenant_id, project_id=project_id, days=days, **counts)
    return counts


def platform_memory_manager(redis_binary: Any, vector_store: Any, *, encryption_service: Any = None) -> Any:
    """The memory manager the pass deletes facts with on a platform worker, which runs no stack's manager.

    Its store reads every tenant's rows over ``redis_binary`` (each call is
    scoped to one tenant and project); ``vector_store`` is the tenant
    vector index, from ``valkey_vector_store.delete_only_store()`` there:
    the platform worker deletes vectors but has no embedding service.
    """
    from motet.core.memory.manager import MemoryManager
    from motet.core.memory.redis_store import RedisStore

    store = RedisStore(redis_client=redis_binary, project_id="default", tenant_id="_stack",
                       encryption_service=encryption_service)
    return MemoryManager(SimpleNamespace(config=None, memory=store, vector=vector_store, vector_error=None))


#: The store key (under the project's memory prefix) holding the summaries whose re-index waits for a pass.
REINDEX_NAME = "retention:reindex_pending"


def _queue_reindex(redis: Any, key: str) -> Callable[[List[Any]], List[str]]:
    """The forget's dispatcher: a kept summary's ``core.memory_vector_index`` is recorded in ``key``, not run.

    The pass runs the set after the forget (``reindex_pending``), so a
    re-index that fails waits for the next pass; the facts and sentences
    the forget deleted stay deleted either way.
    """

    def dispatch(pairs: List[Any]) -> List[str]:
        from motet.core.commands.command_data_classes import MemoryVectorIndexData

        ids: List[str] = []
        for _command, data in pairs:
            if not isinstance(data, MemoryVectorIndexData):
                raise RuntimeError(f"the retention pass queues summary re-indexes only, not {type(data).__name__}")
            redis.sadd(key, data.memory_id)
            ids.append(data.memory_id)
        return ids

    return dispatch


def _manager_forget(manager: Any, tenant_id: str, project_id: str,
                    dispatch: Callable[[List[Any]], List[str]]) -> Callable[[List[str]], int]:
    """The admin forget in ``tenant_id``/``project_id`` as the tenant's service principal, queuing re-indexes with
    ``dispatch``; with no manager, it raises when there is something to delete."""
    from motet.core.security.user_grant_dispatch import tenant_service_principal

    identity = SimpleNamespace(tenant_id=tenant_id, project_id=project_id,
                               principal_id=tenant_service_principal(tenant_id), conversation_id=None, task_id="",
                               dispatch=dispatch)

    def forget(ids: List[str]) -> int:
        if manager is None:
            raise RuntimeError("no memory manager on this worker: facts past their retention cannot be deleted")
        return int(manager.operator_forget(memory_ids=ids, motet_context=identity).get("deleted") or 0)

    return forget


def run_vector_index(tenant_id: str, project_id: str, memory_id: str) -> None:
    """Run ``core.memory_vector_index`` for ``memory_id`` on the tenant's worker, as the tenant's service principal,
    and wait; raise when it fails. A row that is gone answers ``not_found``, which is not a failure."""
    from motet.core.commands.builtin.memory import memory_vector_index
    from motet.core.commands.command_data_classes import MemoryVectorIndexData
    from motet.core.commands.response_models import parse_command_envelope
    from motet.core.security.user_grant_dispatch import tenant_service_principal
    from motet.core.workers import global_invoker

    command = memory_vector_index(task_id=str(uuid.uuid4()), conversation_id="",
                                  data=MemoryVectorIndexData(memory_id=memory_id), tenant_id=tenant_id,
                                  project_id=project_id, principal_id=tenant_service_principal(tenant_id))
    out = global_invoker.execute_command(command) or {}
    envelope = parse_command_envelope(out.get("result", out) if isinstance(out, dict) else out)
    if envelope.status != "success":
        raise RuntimeError(f"core.memory_vector_index failed: "
                           f"{envelope.error.message if envelope.error else envelope.status}")


def reindex_pending(redis: Any, tenant_id: str, project_id: str, *,
                    run: Callable[[str, str, str], None] = run_vector_index,
                    store: Optional[Any] = None) -> Dict[str, int]:
    """Index again every summary waiting in the project's ``REINDEX_NAME`` set; how many went and how many wait.

    Each one that is indexed leaves the set. One that fails stays for the
    next pass; once all were tried, the first failure is raised, so the
    pass counts the project failed.
    """
    mem = store or _store(redis, tenant_id, project_id)
    key = f"{mem._prefix}{REINDEX_NAME}"
    counts = {"reindexed": 0, "waiting": 0}
    first_error: Optional[Exception] = None
    for memory_id in sorted(redis_text(m) for m in (redis.smembers(key) or ())):
        try:
            run(tenant_id, project_id, memory_id)
        except Exception as exc:
            logger.error("memory_retention_reindex_failed", tenant_id=tenant_id, project_id=project_id,
                         memory_id=memory_id, error=str(exc), error_type=type(exc).__name__)
            counts["waiting"] += 1
            first_error = first_error or exc
            continue
        redis.srem(key, memory_id)
        counts["reindexed"] += 1
    if counts["reindexed"] or counts["waiting"]:
        logger.info("memory_retention_reindexed", tenant_id=tenant_id, project_id=project_id, **counts)
    if first_error is not None:
        raise RuntimeError(f"{counts['waiting']} summary re-index(es) wait for the next pass: {first_error}") \
            from first_error
    return counts


def _shelved_exchange_check(redis: Any, tenant_id: str, project_id: str) -> Callable[[str, Dict[str, Any]], bool]:
    """Whether a sealed row of a shelved conversation (its logical key and hash) is an exchange: opened like any
    row of the store."""
    from motet.core.distributed.tenant_keys import tenant_key
    from motet.core.memory.conversation_search import EXCHANGE_TYPE
    from motet.core.security.record_errors import RecordUnreadable

    store = _store(redis, tenant_id, project_id)
    prefix = f"mem:{project_id}:"

    def is_exchange(key: str, mapping: Dict[str, Any]) -> bool:
        try:
            item = store._decrypt_hash_row(key[len(prefix):], tenant_key(tenant_id, key), mapping)
        except RecordUnreadable:
            logger.warning("shelved_row_unreadable", tenant_id=tenant_id, project_id=project_id, key=key)
            return False
        return item is not None and item.type == EXCHANGE_TYPE

    return is_exchange


def prune_memory_records(redis: Any, tenants: Sequence[str], *, manager: Optional[Any] = None,
                         now: Optional[float] = None, vector_store: Optional[Any] = None,
                         retention_for: Callable[[str, str], Periods] = policy_retention,
                         project_ids: Callable[[str], List[str]] = _project_ids,
                         connect: Optional[Callable[[], Any]] = None,
                         reindex: Callable[[str, str, str], None] = run_vector_index) -> Dict[str, Any]:
    """One pass over every tenant's projects; a project's failure is logged and the rest go on.

    A tenant whose Valkey sleeps is left for the first pass after it wakes.
    With ``connect`` (the record's connection), the exchanges of shelved
    conversations past the search retention go from ``records.kv`` too.
    """
    from motet.core.distributed.tenant_valkey_sleep import awake_only, skipped_asleep
    from motet.core.tenancy.tenant_status import tenant_disabled

    moment = time.time() if now is None else float(now)
    report: Dict[str, Any] = {"status": "success", "projects": 0, "deleted": 0, "facts_deleted": 0,
                              "reindexed": 0, "unreadable": 0, "failed": {}}
    for tenant_id in awake_only(tenants):
        if tenant_disabled(tenant_id):
            continue
        try:
            projects = project_ids(tenant_id)
        except Exception as exc:
            if skipped_asleep(exc, what="memory_retention", tenant_id=tenant_id):
                continue
            logger.error("memory_retention_projects_failed", tenant_id=tenant_id, error=str(exc),
                         error_type=type(exc).__name__)
            report["failed"][tenant_id] = str(exc)[:200]
            continue
        for project_id in projects:
            try:
                search_days, fact_days = retention_for(tenant_id, project_id)
                if search_days:
                    counts = prune_project(redis, tenant_id, project_id, days=search_days, now=moment,
                                           vector_store=vector_store)
                    report["deleted"] += counts["deleted"]
                    report["unreadable"] += counts["unreadable"]
                    if connect is not None:
                        from motet.core.records.conversation_shelf import prune_shelved_exchanges

                        with connect() as conn:
                            shelved = prune_shelved_exchanges(
                                conn, tenant_id, project_id, days=search_days, now=moment,
                                is_exchange=_shelved_exchange_check(redis, tenant_id, project_id))
                        report["deleted"] += shelved["deleted"]
                # Superseded facts age out whatever the retention, so every project's facts are checked.
                store = _store(redis, tenant_id, project_id)
                queue = _queue_reindex(redis, f"{store._prefix}{REINDEX_NAME}")
                facts = prune_project_facts(redis, tenant_id, project_id, days=fact_days, now=moment,
                                            forget=_manager_forget(manager, tenant_id, project_id, queue),
                                            store=store)
                report["facts_deleted"] += facts["deleted"]
                report["unreadable"] += facts["unreadable"]
                # Summaries this pass changed, and any an earlier pass could not index.
                report["reindexed"] += reindex_pending(redis, tenant_id, project_id, run=reindex,
                                                       store=store)["reindexed"]
            except Exception as exc:
                if skipped_asleep(exc, what="memory_retention", tenant_id=tenant_id):
                    break
                logger.error("memory_retention_project_failed", tenant_id=tenant_id, project_id=project_id,
                             error=str(exc), error_type=type(exc).__name__, exc_info=True)
                report["failed"][f"{tenant_id}/{project_id}"] = str(exc)[:200]
                continue
            report["projects"] += 1
    if report["failed"]:
        report["status"] = "partial"
    return report


__all__ = ["CURSOR_NAME", "PER_PROJECT_PER_PASS", "Periods", "READS_PER_PROJECT_PER_PASS", "REINDEX_NAME",
           "SUPERSEDED_KEEP_DAYS", "platform_memory_manager", "policy_retention", "prune_memory_records",
           "prune_project", "prune_project_facts", "reindex_pending", "run_vector_index"]
