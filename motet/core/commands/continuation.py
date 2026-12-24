"""
Motet - Command Continuation (Journaled Re-entry)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-21

Description:
    Continuation store for resumable commands. A command decorated with
    ``@motet.command(resumable=True)`` may suspend at a composition call
    with ``suspend=True``: children are enqueued, a continuation node
    (barrier + resume metadata) and a journal of prior composition results
    are persisted, and the Taskiq slice returns without completing the
    command. When the last awaited child finishes, its worker enqueues a
    resume slice that re-enters the body from the top; journaled calls
    return recorded results and execution falls through to the first
    unfinished wait. Resume slices reuse the first slice's transport
    waiter id, so the parked parent (or API root) is woken only by the
    slice that actually completes the command.

    A journal entry's payload (a parked call's response envelope) is sealed
    at flush and at finalize: an envelope under the tenant's key (context
    ``cmd_journal``, bound to the journal's key and the call index) in place
    of the clear ``payload``; ``lookup`` opens it, and an entry that does
    not open raises ``RecordUnreadable``. A journal with a payload needs a
    tenant. Awaiting entries hold child ids and are clear.

    A composition call that raises instead of returning an envelope (a lost
    worker, a dispatch error, a refused read) is recorded as a ``raised``
    entry at its call index: its payload is the exception's class, args and
    attributes, sealed like any payload. ``lookup`` rebuilds and raises that
    exception at the same index on replay, so a body that caught it takes
    the same except path, and the next call keeps its index. A recorded
    class that cannot be rebuilt fails the replay closed.

    Recovery surfaces in this module:
    - ``claim_resume_slice_start`` fail-closes stale resume slices (epoch
      mismatch after a sweeper re-enqueue) so a zombie slice never runs
      the body twice for the same epoch.
    - ``sweep_continuations`` reaps nodes past their deadline (persist an
      error outcome + wake the waiter) and re-enqueues resumes whose
      target worker died between enqueue and pickup.
    - A child's ``cmd:outcome`` TTL is extended when a
      suspended parent's barrier is decremented, so long suspensions can
      still hydrate the journal on resume.

Dependencies:
    - motet.core.distributed.redis_manager: portal-aware Redis client
    - motet.core.distributed.tenant_keys: tenant-prefixed key placement
    - motet.core.workers.taskiq_app: resume slice enqueue
    - motet.core.workers.tenant_wake / the invoker's ``route_waking``: the
      wake on demand for a resume whose seat is parked

Usage:
    from motet.core.commands.continuation import (
        CommandSuspended, ContinuationJournal, load_node, on_child_complete
    )

    journal = ContinuationJournal.load(command_id, tenant_id=tenant_id)
    hit = journal.lookup(0, "do", "core.model_inference")
    if hit is not None:
        payload = hit["payload"]  # recorded envelope dump

Notes:
    - Journal entries are ``completed`` (parsed envelope dump), ``raised``
      (the exception a live call raised) or ``awaiting`` (child command
      ids). Awaiting entries are hydrated from ``cmd:outcome:{child_id}`` on
      the resume slice and finalized in place.
    - A cancelled command's resume is dropped, except a stopped agent
      turn's (``stopped_turn.RESUMES_AFTER_STOP``): it runs once more so
      the turn stores the exchange it has, and its own cancel check ends it.
      Before it stores, it ends the journal's replay (``end_replay``): the
      calls it never reached are not replayed, and the write is live.
    - The node is written provisionally before children are enqueued so a
      fast child cannot race the suspend; ``finalize_suspension`` reports
      whether the barrier already reached zero, in which case the
      suspending slice enqueues the resume itself.
    - Resume enqueue marks the node ``resuming`` (and bumps
      ``resume_epoch``) before the Taskiq message is queued, so a waiting
      worker cannot pick up the slice while the node is still
      ``suspended`` at the prior epoch and drop it as stale.
    - Keys are tenant-prefixed (``{tenant}:cmd:continuation:{id}`` /
      ``{tenant}:cmd:journal:{id}``) when a tenant is known, matching
      ``cmd:outcome`` placement; without a tenant the bare logical key is
      used.
    - The sweeper runs from the parent-coordinator cleanup thread under a
      distributed lock; one sweeper per fleet per interval.
    - Resume routing wakes a parked seat once through the invoker's
      ``route_waking`` (``core.ensure_bundle_seat`` for a hosted bundle's
      command, else ``core.ensure_tenant_seat``) in the slice that enqueues
      the resume; a failed wake or a seat still unroutable fails the
      command closed. A command that needs a hosted bundle's seat never
      falls back to the fresh-worker scan. The sweeper passes
      ``wake=False``: it sends the ensure without waiting and routes the
      resume on a later sweep.
"""

from __future__ import annotations

import importlib
import json
import sys
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import structlog

from motet.core.security.encrypted_payload_store import SEALED_ROW_FIELDS, IsolationContext
from motet.core.security.encryption_contexts import EncryptionContext
from motet.core.utils.redis_decode import decode_bytes
from motet.core.distributed.tenant_keys import scoped_lock_key
from motet.core.distributed.worker_readiness import worker_stream_for

logger = structlog.get_logger(__name__)

_SERVICE = "continuation"

# Node/journal retention safety net. The per-node ``deadline_at`` (derived
# from the command's timeout) is the authoritative bound; Redis TTL covers
# nodes whose sweeper never runs.
CONTINUATION_TTL_SECONDS = 6 * 3600

# Default logical deadline when the suspending command has no timeout.
DEFAULT_DEADLINE_SECONDS = 3600

# A resume enqueued this long ago with a non-fresh target worker is
# considered lost and is re-claimed by the sweeper.
RESUME_STALL_SECONDS = 60

# A worker heartbeat older than this is treated as dead for resume routing.
# Heartbeats fire every 30s; 75s tolerates one missed beat while keeping the
# worst-case lost-resume recovery (staleness + one sweep interval) around
# two minutes.
WORKER_HEARTBEAT_FRESH_SECONDS = 75


class CommandSuspended(BaseException):
    """Internal control flow: a ``suspend=True`` wait reached a live child.

    Raised by composition helpers inside a resumable body and caught by the
    command decorator, which persists the continuation state and returns a
    ``suspended`` envelope for the slice. Never surfaces to command authors.

    Derives from ``BaseException`` (like ``GeneratorExit``) so a body's
    ``except Exception`` blocks — e.g. the agentic loop's model-call error
    handling — cannot intercept a suspension. ``finally`` blocks still run.
    """


def _client():
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client(_SERVICE)


def _scan_client():
    """Sync client for the sweeper's SCAN (portal client whitelists no scan_iter).

    The sweeper runs on the parent-coordinator cleanup thread, never on the
    worker event loop, so a blocking sync client is the right tool there.
    """
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return get_sync_redis_client(_SERVICE)


def _scoped(logical: str, tenant_id: Optional[str]) -> str:
    """A continuation key under the command's tenant (the platform tenant's without one), as ``cmd:outcome`` is."""
    from motet.core.distributed.tenant_keys import tenant_or_platform_key

    return tenant_or_platform_key(tenant_id, logical)


def node_key(command_id: str, tenant_id: Optional[str] = None) -> str:
    return _scoped(f"cmd:continuation:{command_id}", tenant_id)


def journal_key(command_id: str, tenant_id: Optional[str] = None) -> str:
    return _scoped(f"cmd:journal:{command_id}", tenant_id)


def _int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(decode_bytes(value))
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(decode_bytes(value))
    except (TypeError, ValueError):
        return default


def _node_ttl(deadline_at: float) -> int:
    """Redis TTL for node/journal keys: past the deadline plus slack."""
    slack = int(max(0.0, deadline_at - time.time())) + 3600
    return max(CONTINUATION_TTL_SECONDS, slack)


# ---------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------


class JournalMismatchError(RuntimeError):
    """Re-entry produced a different composition call sequence than recorded."""


def _payload_store() -> Any:
    """The envelope logic journal entries are sealed and opened with (its I/O is the journal's own client)."""
    from motet.core.security.encrypted_payload_store import get_sync_encrypted_payload_store

    return get_sync_encrypted_payload_store("continuation")


# Modules a recorded exception class may be imported from on replay when the
# resume slice has not loaded it yet. Anything else must already be loaded.
_REBUILD_IMPORT_ROOTS = ("motet", "motet_sdk")


def _json_form(value: Any) -> Any:
    """``value`` as JSON stores it (a value JSON cannot hold becomes its ``str``)."""
    return json.loads(json.dumps(value, default=str))


def exception_record(exc: BaseException) -> Dict[str, Any]:
    """What a ``raised`` journal entry keeps of ``exc``: class, args, attributes and text."""
    cls = type(exc)
    return {
        "class": f"{cls.__module__}:{cls.__qualname__}",
        "args": _json_form(list(exc.args)),
        "attrs": _json_form(dict(getattr(exc, "__dict__", {}) or {})),
        "message": str(exc),
    }


def rebuild_exception(record: Dict[str, Any]) -> Exception:
    """The exception ``exception_record`` described: same class, args and attributes.

    Built the way pickle rebuilds an exception (``__new__``, then ``args``
    and ``__dict__``), so a class whose ``__init__`` takes keyword-only
    fields still comes back. The class must be an ``Exception`` subclass
    that is loaded or lives under ``motet`` / ``motet_sdk``; anything else
    raises ``ValueError``.
    """
    module_name, _, qualname = str(record.get("class") or "").partition(":")
    if not module_name or not qualname:
        raise ValueError("no exception class recorded")
    module = sys.modules.get(module_name)
    if module is None:
        if module_name.split(".", 1)[0] not in _REBUILD_IMPORT_ROOTS:
            raise ValueError(f"module {module_name!r} is not loaded")
        module = importlib.import_module(module_name)
    cls: Any = module
    for part in qualname.split("."):
        cls = getattr(cls, part)
    if not (isinstance(cls, type) and issubclass(cls, Exception)):
        raise ValueError(f"{module_name}:{qualname} is not an Exception class")
    exc = cls.__new__(cls)
    exc.args = tuple(record.get("args") or ())
    exc.__dict__.update(record.get("attrs") or {})
    return exc


class ContinuationJournal:
    """Per-execution journal cursor for a resumable command body.

    Loaded once at body entry (empty on the first slice), consumed by call
    index as composition helpers execute. New entries accumulate in memory
    and are flushed to Redis only when the slice suspends — a slice that
    completes never needs its journal again.
    """

    def __init__(self, command_id: str, entries: List[Dict[str, Any]],
                 tenant_id: Optional[str] = None, project_id: Optional[str] = None):
        self.command_id = command_id
        self.tenant_id = tenant_id
        self.project_id = project_id
        self._entries = entries
        self._flushed_count = len(entries)
        self._loaded_count = len(entries)
        self._cursor = 0

    @property
    def replaying(self) -> bool:
        """True while re-entry is fast-forwarding calls recorded by a prior slice.

        The cursor advances per composition call; entries loaded from Redis at
        body entry are the recorded prefix. Glue between two recorded calls ran
        in an earlier slice, so side effects gated on this property (event
        emission, telemetry writes) are skipped instead of duplicated. Code
        after the last recorded call never ran before — ``replaying`` is False
        there and execution is live.
        """
        return self._cursor < self._loaded_count

    def end_replay(self) -> None:
        """The body stops here and never resumes: what it does from now on is live, not a replay.

        A stopped agent turn calls it before storing its exchange, so the
        transcript writer takes its live path (sequence, commit) instead of
        the replay stub it writes for a call a prior slice already made.
        """
        self._loaded_count = min(self._loaded_count, self._cursor)

    @property
    def _key(self) -> str:
        return journal_key(self.command_id, self.tenant_id)

    @classmethod
    def load(cls, command_id: str, *, tenant_id: Optional[str] = None,
             project_id: Optional[str] = None) -> "ContinuationJournal":
        raw = _client().lrange(journal_key(command_id, tenant_id), 0, -1)
        entries: List[Dict[str, Any]] = []
        for item in raw or []:
            entries.append(json.loads(decode_bytes(item)))
        return cls(command_id, entries, tenant_id=tenant_id, project_id=project_id)

    def next_index(self) -> int:
        idx = self._cursor
        self._cursor += 1
        return idx

    def next_is(self, command_type: str) -> bool:
        """True when the next recorded call is one of ``command_type`` (nothing is consumed)."""
        return self._cursor < len(self._entries) and self._entries[self._cursor].get("command_type") == command_type

    def lookup(self, index: int, helper: str, command_type: str) -> Optional[Dict[str, Any]]:
        """Return the recorded entry for this call index, hydrating awaits.

        Returns ``None`` when the call is beyond the recording (live).
        Raises ``JournalMismatchError`` when the call site diverges.
        """
        if index >= len(self._entries):
            return None
        entry = self._opened(index, self._entries[index])
        if entry.get("helper") != helper or entry.get("command_type") != command_type:
            raise JournalMismatchError(
                f"resumable command {self.command_id} call #{index}: recorded "
                f"{entry.get('helper')}:{entry.get('command_type')}, re-entry "
                f"executed {helper}:{command_type} — failing closed"
            )
        if entry.get("status") == "raised":
            raise self._recorded_exception(index, entry)
        if entry.get("status") == "awaiting":
            entry = self._hydrate_awaiting(index, entry)
        return entry

    def record_completed(self, index: int, helper: str, command_type: str,
                         payload: Dict[str, Any]) -> None:
        """Record a parked call's parsed envelope dump (in memory until flush)."""
        entry = {
            "index": index,
            "helper": helper,
            "command_type": command_type,
            "status": "completed",
            "payload": payload,
        }
        assert index == len(self._entries), "journal is append-only in call order"
        self._entries.append(entry)

    def record_raised(self, index: int, helper: str, command_type: str,
                      exc: Exception) -> None:
        """Record a live call that raised, so replay raises it again at this index.

        The index was taken before the call; leaving it unrecorded would put
        every later call one index past the journal. The payload (class,
        args, attributes) is sealed like an envelope at flush.
        """
        entry = {
            "index": index,
            "helper": helper,
            "command_type": command_type,
            "status": "raised",
            "payload": {"exception": exception_record(exc)},
        }
        assert index == len(self._entries), "journal is append-only in call order"
        self._entries.append(entry)

    def _recorded_exception(self, index: int, entry: Dict[str, Any]) -> BaseException:
        """The exception a ``raised`` entry recorded; fails closed when it cannot be rebuilt."""
        record = (entry.get("payload") or {}).get("exception") or {}
        try:
            return rebuild_exception(record)
        except Exception as e:
            raise JournalMismatchError(
                f"resumable command {self.command_id} call #{index}: recorded raise "
                f"{record.get('class')!r} cannot be rebuilt ({e}) — failing closed"
            ) from e

    def record_awaiting(self, index: int, helper: str, command_type: str,
                        child_command_ids: List[str]) -> None:
        """Record the suspend point: children enqueued, results pending."""
        entry = {
            "index": index,
            "helper": helper,
            "command_type": command_type,
            "status": "awaiting",
            "child_command_ids": child_command_ids,
        }
        assert index == len(self._entries), "journal is append-only in call order"
        self._entries.append(entry)

    def flush(self, deadline_at: Optional[float] = None) -> None:
        """Persist entries added since the last flush (called at suspend), each payload sealed."""
        new = self._entries[self._flushed_count:]
        if not new:
            return
        key = self._key
        ttl = _node_ttl(deadline_at) if deadline_at else CONTINUATION_TTL_SECONDS
        pipe = _client().pipeline()
        for entry in new:
            pipe.rpush(key, json.dumps(self._sealed(entry)))
        pipe.expire(key, ttl)
        pipe.execute()
        self._flushed_count = len(self._entries)

    # -- sealing ---------------------------------------------------------------

    def entry_key(self, index: int) -> str:
        """The key a journal entry's envelope is bound to: the journal's key and the call index."""
        return f"{self._key}:{int(index)}"

    def _sealed(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """``entry`` as stored: a ``payload`` becomes an envelope under the tenant's key; an awaiting entry is ids."""
        if "payload" not in entry:
            return entry
        if not self.tenant_id:
            raise ValueError(
                f"resumable command {self.command_id}: a journal entry with a payload needs a tenant "
                "(it is sealed under the tenant's key)"
            )
        rest = {k: v for k, v in entry.items() if k != "payload"}
        rest.update(_payload_store().seal_json(
            key=self.entry_key(int(entry["index"])), payload=entry["payload"],
            isolation=IsolationContext(tenant_id=self.tenant_id, project_id=self.project_id or None),
            context=EncryptionContext.CMD_JOURNAL.value,
        ))
        return rest

    def _opened(self, index: int, entry: Dict[str, Any]) -> Dict[str, Any]:
        """``entry`` with its payload opened; a sealed entry that does not open raises ``RecordUnreadable``."""
        if "_envelope" not in entry:
            return entry
        payload = _payload_store().decrypt_json(
            key=self.entry_key(index), data=entry,
            isolation=IsolationContext(tenant_id=str(self.tenant_id or ""), project_id=self.project_id or None),
            context=EncryptionContext.CMD_JOURNAL.value,
        )
        opened = {k: v for k, v in entry.items() if k not in SEALED_ROW_FIELDS}
        opened["payload"] = payload
        self._entries[index] = opened
        return opened

    def clear(self) -> None:
        """Drop journal + node after the command completes."""
        try:
            _client().delete(self._key, node_key(self.command_id, self.tenant_id))
        except Exception as e:
            logger.debug("continuation_journal_clear_failed",
                         command_id=self.command_id, error=str(e))

    # -- awaiting hydration --------------------------------------------------

    def _hydrate_awaiting(self, index: int, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Build the completed entry from children's ``cmd:outcome`` envelopes.

        ``do``: payload is the child's ADR-0029 response.
        ``join`` / ``apply``: payload is a synthetic gather-shaped envelope
        (``data.results`` holds child responses in submission order) so the
        helper's existing unwrap code runs unchanged on replay.
        """
        from motet.core.distributed.redis_command_data_manager import (
            get_redis_command_data_manager,
        )

        manager = get_redis_command_data_manager()
        child_payloads: List[Dict[str, Any]] = []
        for child_id in entry.get("child_command_ids") or []:
            outcome = manager.retrieve_command_wait_outcome(
                child_id, tenant_id=self.tenant_id, project_id=self.project_id
            )
            if not isinstance(outcome, dict):
                raise RuntimeError(
                    f"resumable command {self.command_id} call #{index}: child "
                    f"{child_id} outcome missing on resume — failing closed"
                )
            if outcome.get("status") == "error":
                child_payloads.append({
                    "status": "error",
                    "data": None,
                    "error": {
                        "type": "ChildTransportError",
                        "message": str(outcome.get("error") or "child failed"),
                        "details": {"child_command_id": child_id},
                        "recoverable": False,
                    },
                    "metadata": {
                        "command_id": child_id,
                        "command_type": entry.get("command_type") or "unknown",
                        "execution_time_ms": float(outcome.get("execution_time_ms") or 0.0),
                    },
                })
            else:
                child_payloads.append(outcome.get("result") or {})

        if entry.get("helper") == "do":
            payload = child_payloads[0] if child_payloads else {}
        else:
            failed = sum(
                1 for p in child_payloads
                if isinstance(p, dict) and p.get("status") == "error"
            )
            status = "success" if failed == 0 else (
                "partial_success" if failed < len(child_payloads) else "error"
            )
            payload = {
                "status": status,
                "data": {
                    "results": child_payloads,
                    "total_commands": len(child_payloads),
                    "successful_commands": len(child_payloads) - failed,
                    "failed_commands": failed,
                },
                "error": None if status == "success" else {
                    "type": "GatherExecutionError",
                    "message": (
                        "All suspended children failed" if status == "error"
                        else f"{failed} of {len(child_payloads)} suspended children failed"
                    ),
                    "details": {"failed_commands": failed},
                    "recoverable": False,
                },
                "metadata": {
                    "command_id": self.command_id,
                    "command_type": entry.get("command_type") or "core.gather",
                    "execution_time_ms": 0.0,
                },
            }

        finalized = {
            "index": index,
            "helper": entry.get("helper"),
            "command_type": entry.get("command_type"),
            "status": "completed",
            "payload": payload,
        }
        sealed = json.dumps(self._sealed(finalized))
        # A failed write raises (like ``flush``): the durable journal must not
        # stay "awaiting" while the body goes on with a result that the next
        # re-entry may no longer find among the children's outcome keys.
        _client().lset(self._key, index, sealed)
        self._entries[index] = finalized
        return finalized


# ---------------------------------------------------------------------------
# Continuation node (barrier + resume metadata)
# ---------------------------------------------------------------------------


def create_provisional_node(
    command_id: str,
    *,
    barrier: int,
    child_command_ids: List[str],
    tenant_id: Optional[str],
    project_id: Optional[str],
    cancel_scopes: List[str],
    command_type: str = "",
    deadline_at: Optional[float] = None,
) -> None:
    """Write the node before children are enqueued (closes the fast-child race).

    Status ``suspending``: children may decrement the barrier, but resume
    enqueue waits for ``finalize_suspension`` to store the transport payload.
    ``deadline_at`` is the logical command deadline (start of this suspension
    plus the command timeout); the sweeper fails the command closed past it.
    """
    now = time.time()
    deadline = float(deadline_at) if deadline_at else now + DEFAULT_DEADLINE_SECONDS
    key = node_key(command_id, tenant_id)
    pipe = _client().pipeline()
    pipe.hset(key, mapping={
        "status": "suspending",
        "barrier": barrier,
        "child_command_ids": json.dumps(child_command_ids),
        "tenant_id": tenant_id or "",
        "project_id": project_id or "",
        "cancel_scopes": json.dumps(cancel_scopes or []),
        "command_type": command_type or "",
        "ready": 0,
        "resume_epoch": 0,
        "created_at": now,
        "deadline_at": deadline,
    })
    pipe.expire(key, _node_ttl(deadline))
    pipe.execute()


def finalize_suspension(
    command_id: str,
    *,
    transport_json: str,
    waiter_id: str,
    resume_epoch: int,
    tenant_id: Optional[str] = None,
) -> bool:
    """Store resume metadata; return True when the caller must enqueue resume.

    True means every child already completed while the slice was suspending
    (barrier hit zero before the transport payload existed), so the
    suspending slice itself owns the resume enqueue.
    """
    key = node_key(command_id, tenant_id)
    client = _client()
    deadline = _float(client.hget(key, "deadline_at")) or (
        time.time() + DEFAULT_DEADLINE_SECONDS
    )
    pipe = client.pipeline()
    pipe.hset(key, mapping={
        "status": "suspended",
        "transport": transport_json,
        "waiter_id": waiter_id,
        "resume_epoch": resume_epoch,
        "suspended_at": time.time(),
    })
    pipe.expire(key, _node_ttl(deadline))
    pipe.hget(key, "barrier")
    pipe.hget(key, "ready")
    results = pipe.execute()
    barrier_raw, ready_raw = results[-2], results[-1]
    return _int(barrier_raw) <= 0 or _int(ready_raw) == 1


def load_node(command_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    return _load_node_by_key(node_key(command_id, tenant_id))


def _load_node_by_key(key: str) -> Optional[Dict[str, Any]]:
    raw = _client().hgetall(key)
    if not raw:
        return None
    return {decode_bytes(k): decode_bytes(v) for k, v in raw.items()}


def claim_resume_slice_start(
    command_id: str,
    resume_epoch: int,
    tenant_id: Optional[str] = None,
) -> bool:
    """Epoch guard at resume-slice entry: True to run, False to drop stale.

    A resume slice may be duplicated when the sweeper re-enqueues a resume
    whose original delivery was lost (worker died between enqueue and
    pickup) and the original later arrives anyway. The node's
    ``resume_epoch`` names the one slice allowed to run; anything else
    drops without executing the body (fail closed, no double side effects).
    A missing node means the command already completed, failed closed, or
    was cancelled — also drop.
    """
    key = node_key(command_id, tenant_id)
    client = _client()
    node = _load_node_by_key(key)
    if node is None:
        logger.warning(
            "continuation_resume_slice_no_node",
            command_id=command_id,
            resume_epoch=resume_epoch,
        )
        return False
    node_epoch = _int(node.get("resume_epoch"))
    status = node.get("status")
    if node_epoch != int(resume_epoch) or status not in ("resuming", "executing"):
        logger.warning(
            "continuation_resume_slice_stale_dropped",
            command_id=command_id,
            slice_epoch=resume_epoch,
            node_epoch=node_epoch,
            node_status=status,
        )
        return False
    client.hset(key, "status", "executing")
    return True


def on_child_complete(
    parent_command_id: str,
    child_command_id: str,
    tenant_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Barrier decrement from child post-execute. Returns a resume job or None.

    The atomic HINCRBY guarantees exactly one decrementer observes zero.
    If the node is still ``suspending`` (transport not stored yet) the
    ``ready`` flag hands the enqueue back to ``finalize_suspension``.
    The child's stored ``cmd:outcome`` TTL is extended to
    the node's horizon so a long suspension can still hydrate on resume.

    Only a child the node names (``child_command_ids``) counts. A suspend
    whose enqueue failed partway is journaled as raised and the body goes
    on, so a child it did enqueue can finish under a later suspension's
    node; counting it would resume the parent before that node's own
    children are done. The membership read and the decrement are two
    round trips: an overwrite between them still decrements, and the
    resume then fails closed on the missing outcome.
    """
    key = node_key(parent_command_id, tenant_id)
    client = _client()
    raw_ids = client.hget(key, "child_command_ids")
    if raw_ids is None:
        logger.warning(
            "continuation_child_complete_no_node",
            parent_command_id=parent_command_id,
            child_command_id=child_command_id,
        )
        return None
    if child_command_id not in json.loads(decode_bytes(raw_ids)):
        logger.warning(
            "continuation_child_not_in_barrier",
            parent_command_id=parent_command_id,
            child_command_id=child_command_id,
        )
        return None

    _extend_child_outcome_ttl(
        child_command_id,
        tenant_id=tenant_id,
        deadline_at=_float(client.hget(key, "deadline_at")),
    )

    remaining = int(client.hincrby(key, "barrier", -1))
    if remaining > 0:
        return None

    node = _load_node_by_key(key)
    if node is None:
        return None

    if node.get("status") != "suspended" or not node.get("transport"):
        client.hset(key, "ready", 1)
        logger.debug(
            "continuation_barrier_zero_before_finalize",
            parent_command_id=parent_command_id,
        )
        return None

    return claim_resume(parent_command_id, node, tenant_id=tenant_id)


def _extend_child_outcome_ttl(
    child_command_id: str,
    *,
    tenant_id: Optional[str],
    deadline_at: float,
) -> None:
    """Keep the child's stored envelope alive until the parent's deadline."""
    ttl = _node_ttl(deadline_at) if deadline_at else CONTINUATION_TTL_SECONDS
    client = _client()
    for kind in ("outcome",):
        key = _scoped(f"cmd:{kind}:{child_command_id}", tenant_id)
        try:
            current = client.ttl(key)
            if current is not None and int(current) > 0 and int(current) < ttl:
                client.expire(key, ttl)
        except Exception as e:
            logger.warning(
                "continuation_outcome_ttl_extend_failed",
                child_command_id=child_command_id,
                key=key,
                error=str(e),
            )


def claim_resume(
    command_id: str,
    node: Dict[str, Any],
    tenant_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Claim the resume for this epoch (exactly-once) and build the job."""
    tenant = tenant_id or node.get("tenant_id") or None
    epoch = _int(node.get("resume_epoch"))
    claim_key = f"{node_key(command_id, tenant)}:resume:{epoch}"
    if not _client().set(claim_key, "1", nx=True, ex=CONTINUATION_TTL_SECONDS):
        logger.debug("continuation_resume_already_claimed",
                     command_id=command_id, resume_epoch=epoch)
        return None

    cancel_scopes = json.loads(node.get("cancel_scopes") or "[]")
    if cancel_scopes:
        try:
            from motet.core.distributed.task_control import is_cancelled

            from motet.core.orchestration.turn.stopped_turn import RESUMES_AFTER_STOP

            # A stopped turn still resumes, once, to store the exchange it has (its own cancel check ends it).
            if is_cancelled(cancel_scopes, tenant_id=tenant) and node.get("command_type") not in RESUMES_AFTER_STOP:
                logger.info("continuation_resume_dropped_cancelled",
                            command_id=command_id, resume_epoch=epoch)
                _client().hset(node_key(command_id, tenant), "status", "cancelled")
                return None
        except Exception as e:
            logger.warning("continuation_cancel_check_failed",
                           command_id=command_id, error=str(e))

    return {
        "command_id": command_id,
        "transport": node["transport"],
        "waiter_id": node.get("waiter_id") or "",
        "resume_epoch": epoch + 1,
        "tenant_id": tenant,
    }


def enqueue_resume_slice(job: Dict[str, Any], *, wake: bool = True) -> Optional[str]:
    """Route and enqueue the resume slice; reuse the original waiter id.

    Routing goes through the live worker router with a heartbeat-freshness
    check (worker death is the point of durability; a stale-ready worker
    must not receive the resume). A resume whose seat is parked wakes it
    first (``_select_resume_queue``); ``wake=False`` only requests the
    wake, for a caller that must not wait on a seat start (the sweeper).
    The transport envelope's ``resume_epoch``
    is bumped so the resume slice loads the journal, and the node records
    the enqueue target + time so the sweeper can detect a lost delivery.
    On failure the epoch claim is released so a later sweep can retry; a
    seat whose wake failed, or that woke and still cannot be routed, fails
    the command closed with that error instead.
    """
    from motet.core.commands.public_errors import CommandDispatchError

    try:
        transport = json.loads(job["transport"])
        envelope = transport.get("envelope") or {}
        envelope["resume_epoch"] = int(job["resume_epoch"])
        transport["envelope"] = envelope
        command_data = json.dumps(transport)

        try:
            queue_name, worker_id = _select_resume_queue(command_data, envelope, wake=wake)
        except CommandDispatchError as exc:
            _fail_unroutable_resume(job, exc)
            return None
        if not queue_name:
            logger.error("continuation_resume_no_worker",
                         command_id=job["command_id"])
            _release_resume_claim(job)
            return None

        from motet.core.workers.taskiq_app import enqueue_process_command

        waiter_id = job.get("waiter_id") or str(uuid.uuid4())
        # Mark the node before the queue write. A waiting worker can
        # otherwise pick the slice up while status is still ``suspended``
        # at the prior epoch and drop it as stale (fast-child live race).
        _client().hset(node_key(job["command_id"], job.get("tenant_id")), mapping={
            "status": "resuming",
            "resume_epoch": int(job["resume_epoch"]),
            "resume_worker_id": worker_id or "",
            "resume_enqueued_at": time.time(),
        })
        enqueue_process_command(command_data, queue_name=queue_name, task_id=waiter_id)
        logger.info(
            "continuation_resume_enqueued",
            command_id=job["command_id"],
            resume_epoch=job["resume_epoch"],
            queue_name=queue_name,
        )
        return waiter_id
    except Exception as e:
        logger.error("continuation_resume_enqueue_failed",
                     command_id=job.get("command_id"), error=str(e), exc_info=True)
        _release_resume_claim(job)
        return None


def _fail_unroutable_resume(job: Dict[str, Any], exc: Any) -> None:
    """Fail the suspended command closed: its seat's wake failed, or the seat woke and still cannot be routed."""
    tenant_id = job.get("tenant_id")
    node = load_node(job["command_id"], tenant_id) or {}
    _fail_node_closed(
        job["command_id"],
        node,
        reason=f"Resume could not be routed ({getattr(exc, 'code', None) or 'no_worker_route'}): "
               f"{getattr(exc, 'detail', None) or exc}",
        tenant_id=tenant_id,
    )


def _release_resume_claim(job: Dict[str, Any]) -> None:
    """Undo a claim whose enqueue failed so retry (sweeper) is possible.

    The claim was taken for the node's current epoch (``job['resume_epoch']``
    minus the bump). Without the release, a failed enqueue would strand the
    command: the claim key blocks every later claimant for that epoch.
    """
    try:
        claimed_epoch = int(job.get("resume_epoch") or 1) - 1
        claim_key = (
            f"{node_key(job['command_id'], job.get('tenant_id'))}:resume:{claimed_epoch}"
        )
        _client().delete(claim_key)
        logger.warning(
            "continuation_resume_claim_released",
            command_id=job.get("command_id"),
            resume_epoch=claimed_epoch,
        )
    except Exception as e:
        logger.error("continuation_resume_claim_release_failed",
                     command_id=job.get("command_id"), error=str(e))


def _worker_heartbeat_fresh(worker_id: str) -> bool:
    """True when the worker's readiness heartbeat is recent enough to trust."""
    if not worker_id:
        return False
    try:
        from motet.core.distributed.worker_readiness import get_readiness_service

        info = get_readiness_service().get_worker_info(worker_id)
        if info is None:
            return False
        last = float(getattr(info, "last_heartbeat", 0.0) or 0.0)
        return (time.time() - last) < WORKER_HEARTBEAT_FRESH_SECONDS
    except Exception as e:
        logger.warning("continuation_heartbeat_check_failed",
                       worker_id=worker_id, error=str(e))
        return False


def _select_resume_queue(
    command_data: str,
    envelope: Dict[str, Any],
    *,
    wake: bool = True,
) -> Tuple[Optional[str], Optional[str]]:
    """Pick a live worker queue for the resume slice via the standard router.

    Readiness-set membership can outlive a dead worker by its TTL, so the
    router's pick is re-checked against heartbeat freshness before use.

    A routing failure that is demand for a released seat (the tenant's, or
    a hosted bundle's for that bundle's command) wakes the seat once
    through the invoker's ``route_waking`` (``_wake_tenant_for``) and
    routes again; a failed wake (``tenant_wake_failed``) or a seat still
    unroutable after it (``tenant_waking``) raises ``CommandDispatchError``.
    With ``wake=False`` the ensure is only sent (``request_wake``) and no
    queue is returned, so a later sweep routes the resume once the seat is
    up. A command that needs a hosted bundle's seat never falls back to
    a worker routing did not pick: the fallback scan cannot see bundles.
    Without a router (outside a worker process) the scan is the fallback.
    """
    from motet.core.commands.public_errors import CommandDispatchError, DispatchErrorCode

    routed_stale: Optional[str] = None
    tenant_id: Optional[str] = None
    try:
        from motet.core.commands.distributed import DistributedCommand

        command = DistributedCommand.deserialize_from_transport(command_data)
        tenant_id = getattr(command, "tenant_id", None) or getattr(
            getattr(command, "distributed_context", None), "tenant_id", None
        )
    except Exception as e:
        command = None
        logger.warning("continuation_resume_deserialize_failed", error=str(e))

    try:
        from motet.core.workers.invoker_context import get_distributed_invoker

        if command is None:
            raise RuntimeError("resume command unavailable for router")
        invoker = get_distributed_invoker()
        worker_id = invoker.route_waking(command) if wake else invoker.route(command)
        if _worker_heartbeat_fresh(worker_id):
            return worker_stream_for(worker_id, tenant_id), worker_id
        routed_stale = worker_id
        logger.warning(
            "continuation_resume_routed_worker_stale",
            worker_id=worker_id,
        )
    except CommandDispatchError as e:
        if e.code in (DispatchErrorCode.TENANT_WAKING.value, DispatchErrorCode.TENANT_WAKE_FAILED.value):
            raise
        if not wake and _request_resume_wake(invoker, command, str(e.detail)):
            return None, None
        logger.warning("continuation_resume_routing_failed", error=str(e.detail))
    except Exception as e:
        logger.warning("continuation_resume_routing_failed", error=str(e))

    try:
        needs_side_seat = _resume_needs_side_seat(command)
    except Exception as e:
        # Unknown which seat the slice needs: guessing a worker could run
        # its code elsewhere. No queue: the claim is released and the
        # resume is tried again.
        logger.error("continuation_resume_component_lookup_failed", error=str(e), error_type=type(e).__name__)
        return None, None
    if not needs_side_seat:
        # No usable router pick: any tenant-eligible ready worker with a
        # fresh heartbeat. Same fail-closed tenant rule as live routing
        # (ADR-0151) — a resume must not land on another tenant's pool or
        # on platform.
        fresh = _any_fresh_ready_worker(
            exclude={routed_stale} if routed_stale else None,
            tenant_id=tenant_id,
        )
        if fresh:
            return worker_stream_for(fresh, tenant_id), fresh

    # Last resort: the worker that ran the suspending slice (it may return).
    worker_id = str(envelope.get("parent_worker_id") or "").strip()
    if worker_id:
        return worker_stream_for(worker_id, tenant_id), worker_id
    return None, None


def _resume_needs_side_seat(command: Any) -> bool:
    """Whether the resumed command runs only on a seat other than a Core seat (its component is not core or mcp)."""
    if command is None:
        return False
    from motet.core.workers.components import CORE, MCP, command_component

    return command_component(command) not in (CORE, MCP)


def _request_resume_wake(invoker: Any, command: Any, error: str) -> bool:
    """Send (without waiting) the ensure a parked resume's seat needs; True when one was sent."""
    from motet.core.workers.tenant_wake import request_wake, seat_to_wake, should_wake_for

    tenant_id = str(getattr(command.distributed_context, "tenant_id", "") or "")
    command_type = str(command.get_command_type())
    if not should_wake_for(tenant_id=tenant_id, target_worker_id=None, error=error, command_type=command_type):
        return False
    seat = seat_to_wake(command)
    if seat is None:
        return False
    try:
        request_wake(tenant_id, send=invoker.send, seat=seat)
    except Exception as e:
        logger.error("continuation_resume_wake_request_failed", tenant_id=tenant_id, command_type=command_type,
                     error=str(e), error_type=type(e).__name__)
        return False
    logger.info("continuation_resume_wake_requested", tenant_id=tenant_id, command_type=command_type)
    return True


def _any_fresh_ready_worker(
    exclude: Optional[set] = None,
    tenant_id: Optional[str] = None,
) -> Optional[str]:
    """First tenant-eligible ready Core worker with a fresh heartbeat, or None.

    Applies the same fail-closed tenant compute domain rule as the router
    (ADR-0151): a resume for tenant T only lands on a worker assigned to T
    once T's domain is provisioned; blank checkout-pool workers are skipped,
    and so is any worker that does not serve ``core``.
    """
    try:
        from motet.core.distributed.worker_readiness import get_readiness_service
        from motet.core.workers.routing.filters.tenant import worker_eligible_for_tenant

        service = get_readiness_service()
        for worker_id in service.get_ready_workers():
            if exclude and worker_id in exclude:
                continue
            if not _worker_heartbeat_fresh(worker_id):
                continue
            try:
                from motet.core.distributed.worker_tenancy import routing_tenant

                info = service.get_worker_info(worker_id)
                assigned = routing_tenant(worker_id, getattr(info, "assigned_tenant_id", None) if info else None)
            except Exception:
                info, assigned = None, None
            if not worker_eligible_for_tenant(assigned, tenant_id):
                continue
            if "core" not in set(getattr(info, "serves", None) or ()):
                continue
            return worker_id
    except Exception as e:
        logger.warning("continuation_fresh_worker_scan_failed", error=str(e))
    return None


# ---------------------------------------------------------------------------
# Sweeper (deadline reap + lost-resume recovery)
# ---------------------------------------------------------------------------


def sweep_continuations(
    *,
    now: Optional[float] = None,
    stall_seconds: float = RESUME_STALL_SECONDS,
) -> Dict[str, int]:
    """Reap expired continuation nodes and recover lost resumes.

    Runs fleet-wide under a distributed lock (see
    ``run_continuation_sweep``). Per node:

    - past ``deadline_at`` → fail closed: persist an error ``cmd:outcome``
      for the suspended command, wake its waiter, drop node + journal.
    - ``resuming`` for longer than *stall_seconds* with a dead/stale target
      worker → re-claim and re-enqueue on a fresh worker. The epoch bump
      makes the original delivery, if it ever arrives, drop at the slice
      guard.
    - ``suspended`` with barrier already ≤ 0 for longer than
      *stall_seconds* → the enqueue handoff was lost (e.g. the finalizing
      worker died mid-suspend); claim and enqueue now.
    - ``cancelled`` → drop node + journal.

    Returns counters for observability.
    """
    ts = now if now is not None else time.time()
    stats = {"scanned": 0, "expired": 0, "reenqueued": 0, "cleaned": 0}
    client = _client()

    from motet.core.distributed.tenant_valkey_sleep import skipped_tenant
    from motet.core.tenancy.tenant_projection import scan_each_tenant

    # Each tenant's nodes in turn, the platform tenant's (a tenantless command's) included.
    nodes = scan_each_tenant(_scan_client(), "cmd:continuation:*", platform=True, count=200)
    for raw_key in nodes:
        key = decode_bytes(raw_key)
        if ":resume:" in key.split("cmd:continuation:", 1)[-1]:
            continue  # epoch claim key, not a node
        stats["scanned"] += 1
        owner = key.split(":", 1)[0]
        command_id = key.rsplit("cmd:continuation:", 1)[-1]
        status = ""

        try:
            node = _load_node_by_key(key)
            if not node:
                continue
            tenant_id = node.get("tenant_id") or None
            status = node.get("status") or ""

            if status == "cancelled":
                client.delete(key, journal_key(command_id, tenant_id))
                stats["cleaned"] += 1
                continue

            deadline_at = _float(node.get("deadline_at"))
            if deadline_at and ts > deadline_at:
                _fail_node_closed(
                    command_id, node,
                    reason=(
                        f"Suspended command exceeded its deadline "
                        f"({int(deadline_at - _float(node.get('created_at'), deadline_at))}s)"
                    ),
                    tenant_id=tenant_id,
                )
                stats["expired"] += 1
                continue

            if status == "resuming":
                enqueued_at = _float(node.get("resume_enqueued_at"))
                stalled = enqueued_at and (ts - enqueued_at) > stall_seconds
                if stalled and not _worker_heartbeat_fresh(
                    str(node.get("resume_worker_id") or "")
                ):
                    job = claim_resume(command_id, node, tenant_id=tenant_id)
                    if job and enqueue_resume_slice(job, wake=False):
                        stats["reenqueued"] += 1
                        logger.warning(
                            "continuation_sweeper_reenqueued_resume",
                            command_id=command_id,
                            resume_epoch=job["resume_epoch"],
                        )
                continue

            if status == "suspended" and _int(node.get("barrier")) <= 0:
                suspended_at = _float(node.get("suspended_at"))
                if suspended_at and (ts - suspended_at) > stall_seconds:
                    job = claim_resume(command_id, node, tenant_id=tenant_id)
                    if job and enqueue_resume_slice(job, wake=False):
                        stats["reenqueued"] += 1
                        logger.warning(
                            "continuation_sweeper_recovered_lost_enqueue",
                            command_id=command_id,
                            resume_epoch=job["resume_epoch"],
                        )
        except Exception as e:
            if skipped_tenant(e, what="continuation sweep", tenant_id=owner):
                continue  # the tenant fell asleep since the scan: a sweep that finds it awake reads the node
            logger.error(
                "continuation_sweep_node_failed",
                command_id=command_id,
                node_status=status,
                error=str(e),
                exc_info=True,
            )

    if stats["expired"] or stats["reenqueued"] or stats["cleaned"]:
        logger.info("continuation_sweep_completed", **stats)
    return stats


def _fail_node_closed(
    command_id: str,
    node: Dict[str, Any],
    *,
    reason: str,
    tenant_id: Optional[str],
) -> None:
    """Persist an error outcome for the suspended command and wake its waiter.

    The parked parent (or API root) is unblocked with a structured error
    instead of waiting out its own timeout; node and journal are dropped so
    a late child completion decrements nothing.
    """
    logger.error(
        "continuation_node_failed_closed",
        command_id=command_id,
        reason=reason,
        node_status=node.get("status"),
    )
    from motet.core.distributed.redis_command_data_manager import (
        get_redis_command_data_manager,
    )
    from motet.core.distributed.task_control import signal_command_result

    envelope = {
        "status": "error",
        "error": reason,
        "result": None,
        "command_type": node.get("command_type") or "unknown",
        "command_id": command_id,
        "execution_time_ms": 0,
        "tenant_id": tenant_id,
        "project_id": node.get("project_id") or None,
    }
    manager = get_redis_command_data_manager()
    manager.store_command_wait_outcome(
        command_id=command_id,
        envelope=envelope,
        tenant_id=tenant_id,
        project_id=node.get("project_id") or None,
    )
    waiter_id = str(node.get("waiter_id") or "").strip()
    if waiter_id:
        signal_command_result(waiter_id, tenant_id)
    _client().delete(
        node_key(command_id, tenant_id),
        journal_key(command_id, tenant_id),
    )


def run_continuation_sweep(lock_ttl_seconds: int = 55) -> Optional[Dict[str, int]]:
    """Fleet-singleton sweep entry point for periodic callers.

    Acquires a distributed lock so only one worker sweeps per interval;
    returns the sweep stats, or None when another worker holds the lock.
    """
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync

    lock = acquire_distributed_lock_sync(
        _SERVICE, scoped_lock_key(None, "continuation:sweep"), ttl_seconds=lock_ttl_seconds
    )
    if not lock:
        return None
    try:
        stats = sweep_continuations()
        # Turns that wait for a conversation whose turn was lost with its worker.
        from motet.core.orchestration.turn.turn_inbox import sweep_waiting_conversations

        sweep_waiting_conversations()
        return stats
    finally:
        try:
            lock.release_sync()
        except Exception as e:
            logger.warning("continuation_sweep_lock_release_failed", error=str(e))
