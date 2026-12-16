"""
Motet - Keeping a workspace awake: a person keeps one chat's workspace running while the rest of the tenant sleeps

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    A managed process is not activity: the idle release releases a quiet
    tenant's workspaces with its workers. A conversation's owner may keep
    one of the chat's workspaces running instead, for a time they choose
    (1, 4 or 8 hours, or "until it finishes", each held to the
    organization's cap). Only that workspace stays up: the tenant's
    workers, MCP server seats and Valkey are released and sleep as usual.

    **The record** is in the tenant's Valkey, one per workspace seat, in
    the hash ``{T}:workspace:keep_awake`` (seat id to JSON): who approved
    it (``approved_by``) and when (``approved_at``), when it ends
    (``ends_at``), the choice it was made with (``choice``) and the
    conversation (``conversation_id``). ``KeepAwake.hold`` is the hold
    the workspace's proxy holds that a renewal keeps fresh: the hold's id
    and its origin (``workspace_entries.HoldOrigin.as_dict``: who and what
    to read, never a value), kept in ``{T}:workspace:holds`` (seat id to
    JSON) by the worker that sent it (``note_hold``), whatever the
    keep-awake, so a keep-awake started on a workspace that already holds
    one has it. A hold with no sign-in to renew clears the seat's entry.
    The hold also keeps the earliest held sign-in's expiry as last sent
    (``expires_at``: the worker's, then each renewal's) and when the
    platform last renewed it (``renewed_at``). The platform's renewal
    (``seats.keep_awake_renewal``) updates it with ``renewed_hold`` and
    stops following it with ``drop_hold``, each only while the seat's kept
    hold is still that one (``HOLD_CAS_SCRIPT``).

    **The mark.** Beside it, the platform's seat registry keeps the time
    it ends (``SeatRegistry.keep_awake``, lapsing then) with the
    conversation, the choice, the principal who started it, when, and the
    conversation's project (``start``'s ``project_id``, from the API), and
    the principal again beside it (``kept_awake_by``): the renewal holds a
    hold's person, project and conversation to these, which no seat
    writes. A hold the renewal refuses writes an Audit row
    (``record_hold_refused``, ``HOLD_REFUSED``). The idle pass
    reads only the mark, so it never wakes the tenant's Valkey for it; a
    keep-awake is in force while its mark is live and its record is there
    (``get``). Ending one drops both (``stop``); a discarded workspace
    (a reset, a deleted conversation) drops its mark, and a record left
    with no live mark is inert and pruned when next read.

    **The organization's setting**: on unless its admin turned it off,
    for at most its cap (``tenant_domains.effective_keep_awake_cap_seconds``:
    8 hours by default, never past 24). A start past the cap is held to
    it; a start when it is off, of a workspace with no program running at
    its last call, or of a workspace the chat does not have, is refused
    (``KeepAwakeRefused``, with the cause in the person's words).

    **When it ends**: at its end time (the mark lapses, and the idle pass
    ends it, ``end_lapsed``), when the person or an admin stops it, when
    the organization is disabled, when its job finishes (``FINISHED``),
    when the workspace is discarded, when the idle pass sees the
    workspace's last call report no managed process running (``sweep``),
    and when the renewal finds the mark in force and the record gone
    (``RECORD_LOST``).

    **The end-of-job line.** Every ending but a discard goes through
    ``stop``, which keeps how it ended (``Ending``: finished, the time
    chosen, the organization's cap, stopped by its person or an admin, the
    organization) beside the seat's record in the platform's registry for a
    week (``note_ending``). The chat reads it when the person comes back
    and shows one line ("Your job finished at 3:12 PM; the workspace went
    to sleep."); a new keep-awake of the workspace clears it.

Dependencies:
    - motet.core.distributed.redis_manager: the portal-aware client for the tenant's Valkey
    - motet.core.distributed.tenant_keys: ``tenant_key``
    - motet.core.distributed.seats.registry: the platform's mark, and how the last keep-awake ended
    - motet.core.distributed.seats.workspace_usage: the managed processes a workspace's last call reported running
    - motet.core.tenancy.tenant_domains: the organization's setting and cap
    - motet.core.audit.events: ``record_api_action``, the Audit row of each start and stop
    - motet.core.execution.workspace_entries: ``HoldOrigin`` (read back from the record)

Usage:
    from motet.core.distributed.seats import keep_awake

    kept = keep_awake.start("acme", "workspace_72e83b45c66f", conversation_id="c1", principal_id="ada",
                            choice="4h")      # KeepAwake, or KeepAwakeRefused with the cause
    keep_awake.get("acme", "workspace_72e83b45c66f")          # in force, or None
    keep_awake.stop("acme", "workspace_72e83b45c66f", by="ada", reason=keep_awake.BY_PERSON)
    keep_awake.endings(["workspace_72e83b45c66f"])          # how its last one ended, for the chat
    keep_awake.note_hold("acme", "workspace_72e83b45c66f", "h-1f2e", origin, expires_at=1763920800.0)  # a worker
    keep_awake.renewed_hold("acme", "workspace_72e83b45c66f", kept.hold, expires_at=1763924400.0)  # the renewal
    keep_awake.sweep("acme", registry, running_workspaces, now=time.time())    # the idle pass

Notes:
    - Nothing here holds or logs a credential's value; a hold's origin
      names the person, the consumer and each credential's proxy part.
    - ``note_hold`` is best effort: a request's answer never depends on
      it, so a write that fails is logged and the request goes on.
    - A start and a person's or an admin's stop write their Audit row
      first (``workspace.keep_awake_started`` / ``_stopped``) and change
      nothing when it cannot be written; the platform's own ends (no
      program running, the end time reached) write theirs without that
      condition.
    - The platform's mark is kept a day past its end, lapsed, so the idle
      pass sees a keep-awake reach its end time, whether the tenant's
      Valkey is awake (``sweep``) or asleep (``end_lapsed`` with
      ``tenant_valkey=False``, which reads and writes the platform only).
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

import structlog

logger = structlog.get_logger(__name__)

KEEP_AWAKE_LOGICAL = "workspace:keep_awake"
HOLDS_LOGICAL = "workspace:holds"

#: The choices a person keeps a workspace running for, in seconds; "until it finishes" lasts the cap.
UNTIL_FINISHED = "until_finished"
CHOICES: Dict[str, Optional[int]] = {"1h": 3600, "4h": 4 * 3600, "8h": 8 * 3600, UNTIL_FINISHED: None}

#: The Audit rows' command types.
STARTED = "workspace.keep_awake_started"
STOPPED = "workspace.keep_awake_stopped"
#: A hold the platform's renewal refused to read (not the keep-awake's to renew, or the organization's setting off).
HOLD_REFUSED = "workspace.keep_awake_hold_refused"

#: Why a keep-awake ended, as ``stop`` takes it (``reason``) and the Audit row names it.
FINISHED = "finished"
NO_PROGRAM = "no program runs in it any more"
LAPSED = "its end time was reached"
BY_PERSON = "stopped by its person"
BY_ADMIN = "stopped by an admin"
TENANT_DISABLED = "the organization was disabled"
#: The platform's mark is in force and the record in the tenant's Valkey is gone (lost with its data, or removed).
RECORD_LOST = "its record in the organization's data is gone"

#: How a keep-awake ended, in the chat's words (``Ending.kind``): its job finished, its end time came (the one the
#: person chose, or the organization's cap for "until it finishes"), its person or an admin stopped it, or the
#: organization ended it. ``stopped`` for any other reason.
ENDING_KINDS = ("finished", "time_chosen", "cap_reached", "stopped_by_person", "stopped_by_admin", "organization",
                "stopped")
_KIND_OF_REASON = {FINISHED: "finished", NO_PROGRAM: "finished", BY_PERSON: "stopped_by_person",
                   BY_ADMIN: "stopped_by_admin", TENANT_DISABLED: "organization"}

#: How long how a keep-awake ended is kept for its chat.
ENDING_KEEP_S = 7 * 24 * 3600


class KeepAwakeRefused(ValueError):
    """A keep-awake the organization or the workspace does not allow now; the message is the cause, for the person.

    ``why`` names the rule: ``off`` (the organization does not allow it), ``cap`` (a duration past its cap),
    ``choice`` (no such choice) or ``idle`` (no program runs in the workspace).
    """

    def __init__(self, message: str, why: str) -> None:
        super().__init__(message)
        self.why = why


class KeepAwakeUnrecorded(RuntimeError):
    """The Audit row of a start or a stop could not be written: nothing changed."""


@dataclass(frozen=True)
class HeldHold:
    """The hold a workspace's proxy holds that a renewal keeps fresh: its id, how to read it again, and when the
    earliest sign-in it holds expires."""

    hold_id: str
    #: ``HoldOrigin.as_dict()``: who and what to read, never a value.
    origin: Dict[str, Any]
    noted_at: float
    #: The earliest held sign-in's expiry as last sent to the seat (epoch seconds; 0 when none is known): by the
    #: worker with the hold, then by each renewal the seat took.
    expires_at: float = 0.0
    #: When the platform's renewal last sent it (0 before the first).
    renewed_at: float = 0.0

    def hold_origin(self) -> Any:
        """The origin as ``workspace_entries.HoldOrigin``; ``ValueError`` for one that cannot be read back."""
        from motet.core.execution.workspace_entries import HoldOrigin

        return HoldOrigin.from_dict(self.origin)

    def as_dict(self) -> Dict[str, Any]:
        return {"hold_id": self.hold_id, "origin": self.origin, "noted_at": self.noted_at,
                "expires_at": self.expires_at, "renewed_at": self.renewed_at}

    @classmethod
    def from_dict(cls, raw: Any) -> Optional["HeldHold"]:
        if not isinstance(raw, dict) or not raw.get("hold_id") or not isinstance(raw.get("origin"), dict):
            return None
        try:
            return cls(hold_id=str(raw["hold_id"]), origin=dict(raw["origin"]),
                       noted_at=float(raw.get("noted_at") or 0), expires_at=float(raw.get("expires_at") or 0),
                       renewed_at=float(raw.get("renewed_at") or 0))
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True)
class KeepAwake:
    """One person's keep-awake of one workspace seat."""

    tenant_id: str
    seat_id: str
    conversation_id: str
    #: The principal who approved it (the conversation's owner).
    approved_by: str
    approved_at: float
    ends_at: float
    #: The choice it was made with ("1h", "4h", "8h", "until_finished").
    choice: str
    #: The hold it keeps fresh; None when the workspace holds no sign-in to renew.
    hold: Optional[HeldHold] = None

    def record(self) -> Dict[str, Any]:
        """The record as stored (the hold is kept beside it, by the worker that sent it)."""
        return {"seat_id": self.seat_id, "conversation_id": self.conversation_id, "approved_by": self.approved_by,
                "approved_at": self.approved_at, "ends_at": self.ends_at, "choice": self.choice}

    @classmethod
    def from_record(cls, tenant_id: str, raw: Any, hold: Optional[HeldHold] = None) -> Optional["KeepAwake"]:
        if not isinstance(raw, dict):
            return None
        try:
            return cls(tenant_id=tenant_id, seat_id=str(raw["seat_id"]),
                       conversation_id=str(raw.get("conversation_id") or ""), approved_by=str(raw["approved_by"]),
                       approved_at=float(raw["approved_at"]), ends_at=float(raw["ends_at"]),
                       choice=str(raw.get("choice") or ""), hold=hold)
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class Ending:
    """How a workspace's last keep-awake ended, kept for its chat to show the person on their return."""

    seat_id: str
    conversation_id: str
    #: One of ``ENDING_KINDS``.
    kind: str
    #: Epoch seconds it ended (its end time, for one that reached it).
    ended_at: float
    #: The choice it was made with ("1h", "4h", "8h", "until_finished", or a number of seconds); empty when unknown.
    choice: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"seat_id": self.seat_id, "conversation_id": self.conversation_id, "kind": self.kind,
                "ended_at": self.ended_at, "choice": self.choice}

    @classmethod
    def from_dict(cls, raw: Any) -> Optional["Ending"]:
        if not isinstance(raw, dict) or raw.get("kind") not in ENDING_KINDS:
            return None
        try:
            return cls(seat_id=str(raw["seat_id"]), conversation_id=str(raw.get("conversation_id") or ""),
                       kind=str(raw["kind"]), ended_at=float(raw["ended_at"]), choice=str(raw.get("choice") or ""))
        except (KeyError, TypeError, ValueError):
            return None


def ending_kind(reason: str, *, lapsed: bool, choice: str) -> str:
    """The chat's kind of ending for a stop with ``reason``; a lapsed mark reached its end time, whatever the reason."""
    if lapsed or reason == LAPSED:
        return "cap_reached" if choice == UNTIL_FINISHED else "time_chosen"
    return _KIND_OF_REASON.get(reason, "stopped")


def _client() -> Any:
    from motet.core.distributed.redis_manager import get_portal_redis_client

    return get_portal_redis_client("workspace_keep_awake")


def record_key(tenant_id: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, KEEP_AWAKE_LOGICAL)


def holds_key(tenant_id: str) -> str:
    from motet.core.distributed.tenant_keys import tenant_key

    return tenant_key(tenant_id, HOLDS_LOGICAL)


def _registry(registry: Any = None) -> Any:
    from motet.core.distributed.seats.registry import get_seat_registry

    return registry or get_seat_registry()


def _loads(raw: Any) -> Any:
    from motet.core.utils.redis_decode import redis_text

    try:
        return json.loads(redis_text(raw)) if raw is not None else None
    except (TypeError, ValueError):
        return None


# --- the organization's setting ---


def cap_seconds(tenant_id: str, domain: Any = None) -> int:
    """The longest one keep-awake of the tenant lasts."""
    from motet.core.tenancy.tenant_domains import effective_keep_awake_cap_seconds, get_tenant_domain

    return effective_keep_awake_cap_seconds(domain if domain is not None else get_tenant_domain(tenant_id))


def allowed(tenant_id: str, domain: Any = None) -> bool:
    """Whether the tenant's people may keep a workspace running."""
    from motet.core.tenancy.tenant_domains import get_tenant_domain, keep_awake_enabled

    return keep_awake_enabled(domain if domain is not None else get_tenant_domain(tenant_id))


#: The shortest duration a keep-awake may be asked for.
MIN_DURATION_S = 60


def ends_at_for(choice: str, *, cap: int, now: float, duration_s: Optional[int] = None) -> float:
    """When a keep-awake made now ends: ``choice`` held to ``cap`` ("until it finishes" is the cap), or
    ``duration_s``, which past the cap is refused."""
    if duration_s is not None:
        if duration_s < MIN_DURATION_S:
            raise KeepAwakeRefused(f"Keep it running for at least {MIN_DURATION_S} seconds.", "choice")
        if duration_s > cap:
            raise KeepAwakeRefused(f"This organization keeps a workspace running for at most {hours_text(cap)}.", "cap")
        return now + duration_s
    if choice not in CHOICES:
        raise KeepAwakeRefused(f"Choose how long to keep it running: {', '.join(CHOICES)}.", "choice")
    chosen = CHOICES[choice]
    return now + (cap if chosen is None else min(chosen, cap))


def hours_text(seconds: float) -> str:
    """A duration in the person's words: "8 hours", "1 hour", "90 minutes"."""
    minutes = int(round(seconds / 60))
    if minutes % 60:
        return f"{minutes} minutes"
    hours = minutes // 60
    return f"{hours} hour{'s' if hours != 1 else ''}"


# --- the record ---


def get(tenant_id: str, seat_id: str, *, now: Optional[float] = None, registry: Any = None) -> Optional[KeepAwake]:
    """The keep-awake in force on ``seat_id``: its record, with its hold, while the platform's mark is live; else
    None. A record past its end, or left with no mark, is dropped. Raises when the tenant's Valkey cannot be read."""
    at = time.time() if now is None else float(now)
    marks = _registry(registry).kept_awake_until([seat_id], now=at)
    pipe = _client().pipeline(transaction=False)
    pipe.hget(record_key(tenant_id), seat_id)
    pipe.hget(holds_key(tenant_id), seat_id)
    raw, held = pipe.execute()
    kept = KeepAwake.from_record(tenant_id, _loads(raw), HeldHold.from_dict(_loads(held)))
    if kept is None:
        return None
    if kept.ends_at <= at or seat_id not in marks:
        _client().hdel(record_key(tenant_id), seat_id)
        return None
    return kept


def list_active(tenant_id: str, *, now: Optional[float] = None, registry: Any = None) -> List[KeepAwake]:
    """Every keep-awake in force in the tenant, soonest end first; inert records are dropped. Raises when the tenant's
    Valkey cannot be read."""
    at = time.time() if now is None else float(now)
    pipe = _client().pipeline(transaction=False)
    pipe.hgetall(record_key(tenant_id))
    pipe.hgetall(holds_key(tenant_id))
    records, holds = pipe.execute()
    from motet.core.utils.redis_decode import redis_text

    holds_by_seat = {redis_text(k): HeldHold.from_dict(_loads(v)) for k, v in (holds or {}).items()}
    found = {redis_text(k): KeepAwake.from_record(tenant_id, _loads(v), holds_by_seat.get(redis_text(k)))
             for k, v in (records or {}).items()}
    marks = _registry(registry).kept_awake_until(list(found), now=at)
    live = [kept for seat_id, kept in found.items() if kept is not None and kept.ends_at > at and seat_id in marks]
    inert = [seat_id for seat_id, kept in found.items() if kept is None or kept not in live]
    if inert:
        _client().hdel(record_key(tenant_id), *inert)
    return sorted(live, key=lambda kept: kept.ends_at)


def _audit(tenant_id: str, principal_id: str, command_type: str, detail: str, conversation_id: str,
           *, strict: bool) -> None:
    from motet.core.audit.events import record_api_action

    record_api_action({
        "command_id": str(uuid.uuid4()), "command_type": command_type, "tenant_id": tenant_id,
        "principal_id": principal_id, "conversation_id": conversation_id,
        "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), "detail": detail,
    }, strict=strict)


def record_hold_refused(tenant_id: str, seat_id: str, *, approver: str, conversation_id: str, hold_id: str,
                        why: str) -> None:
    """An Audit row for a hold the platform's renewal refused to read (``HOLD_REFUSED``), named by the keep-awake's
    approver: a forged or stale hold in the tenant's Valkey shows on the organization's record, not only in a log.
    Best effort: a row that cannot be written is logged, and nothing was read either way."""
    try:
        _audit(tenant_id, approver or "platform", HOLD_REFUSED, f"{seat_id}: hold {hold_id[:8]} refused: {why}",
               conversation_id, strict=False)
    except Exception as exc:
        logger.warning("keep_awake_hold_refused_unrecorded", tenant_id=tenant_id, seat_id=seat_id, why=why,
                       error_type=type(exc).__name__, error=str(exc))


def start(
    tenant_id: str, seat_id: str, *, conversation_id: str, principal_id: str, choice: str = "",
    duration_s: Optional[int] = None, now: Optional[float] = None, registry: Any = None, domain: Any = None,
    project_id: str = "",
) -> KeepAwake:
    """Keep the workspace ``seat_id`` running for ``choice``, held to the organization's cap, or for ``duration_s``
    within it; the Audit row first. ``project_id`` is the conversation's project, kept on the platform's mark for the
    renewal to hold a hold to.

    Refused (``KeepAwakeRefused``) when the organization has it off, for a
    duration past its cap, or when the workspace's last call reported no
    program running. A keep-awake already in force is replaced by this one
    (its new end, its approver). ``KeepAwakeUnrecorded`` when the Audit
    row could not be written.
    """
    from motet.core.distributed.seats.workspace_usage import read_usage

    at = time.time() if now is None else float(now)
    if not allowed(tenant_id, domain):
        raise KeepAwakeRefused("This organization does not let workspaces be kept running; an admin can turn it on.",
                               "off")
    cap = cap_seconds(tenant_id, domain)
    ends_at = ends_at_for(choice, cap=cap, now=at, duration_s=duration_s)
    if duration_s is not None:
        choice = f"{int(duration_s)}s"
    report = read_usage(tenant_id).get(seat_id)
    if report is None or not report.running:
        raise KeepAwakeRefused("Nothing is running in this workspace. Start the program first: a workspace is kept "
                               "running only while a program runs in it.", "idle")
    kept = KeepAwake(tenant_id=tenant_id, seat_id=seat_id, conversation_id=conversation_id, approved_by=principal_id,
                     approved_at=at, ends_at=ends_at, choice=choice)
    held = (f"until it finishes, at most {hours_text(cap)}" if choice == UNTIL_FINISHED
            else hours_text(ends_at - at))
    try:
        _audit(tenant_id, principal_id, STARTED, f"{seat_id} kept running {held}, until {_utc(ends_at)}",
               conversation_id, strict=True)
    except Exception as exc:
        logger.error("keep_awake_start_unrecorded", tenant_id=tenant_id, seat_id=seat_id, error=str(exc),
                     error_type=type(exc).__name__)
        raise KeepAwakeUnrecorded("The Audit record cannot be written; the workspace was not kept running") from exc
    _client().hset(record_key(tenant_id), seat_id, json.dumps(kept.record()))
    reg = _registry(registry)
    reg.keep_awake(seat_id, ends_at, now=at, by=principal_id, conversation_id=conversation_id, choice=choice,
                   project_id=project_id)
    reg.forget_keep_awake_ended(seat_id)  # how an earlier one ended is not this one's news
    logger.info("keep_awake_started", tenant_id=tenant_id, seat_id=seat_id, conversation_id=conversation_id,
                approved_by=principal_id, choice=choice, ends_at=ends_at, cap_s=cap)
    return get(tenant_id, seat_id, now=at, registry=registry) or kept


def stop(
    tenant_id: str, seat_id: str, *, by: str, reason: str, conversation_id: str = "", strict: bool = True,
    registry: Any = None, now: Optional[float] = None, tenant_valkey: bool = True,
) -> bool:
    """End the keep-awake of ``seat_id`` (its mark and its record); True when one was there to end.

    ``by`` is who ended it (a principal, or ``platform``) and ``reason`` is
    why (``FINISHED``, ``LAPSED``, ``BY_PERSON`` ...), for the Audit row,
    written first; with ``strict`` a row that cannot be written changes
    nothing (``KeepAwakeUnrecorded``). A mark past its end (lapsed, not yet
    ended) ends as reaching its end time, whatever ``reason`` says. Then
    how it ended is kept for its chat (``note_ending``: the one place the
    end-of-job line comes from). ``tenant_valkey`` False leaves the record
    in the tenant's Valkey alone (it sleeps; a record with no mark is inert
    and pruned when next read). The workspace is then released by the idle
    pass like any other.
    """
    reg = _registry(registry)
    at = time.time() if now is None else float(now)
    mark = reg.keep_awake_marks([seat_id]).get(seat_id)
    lapsed = mark is not None and mark["until"] <= at
    why = LAPSED if lapsed else reason
    if mark is not None:
        try:
            _audit(tenant_id, by, STOPPED, f"{seat_id}: {why}", conversation_id or mark["conversation_id"],
                   strict=strict)
        except Exception as exc:
            logger.error("keep_awake_stop_unrecorded", tenant_id=tenant_id, seat_id=seat_id, error=str(exc),
                         error_type=type(exc).__name__)
            raise KeepAwakeUnrecorded("The Audit record cannot be written; the workspace is still kept running") from exc
    reg.end_keep_awake(seat_id)
    if tenant_valkey:
        _client().hdel(record_key(tenant_id), seat_id)
    if mark is None:
        return False
    ending = Ending(seat_id=seat_id, conversation_id=conversation_id or mark["conversation_id"],
                    kind=ending_kind(reason, lapsed=lapsed, choice=mark["choice"]),
                    ended_at=mark["until"] if lapsed else at, choice=mark["choice"])
    note_ending(ending, registry=reg)
    logger.info("keep_awake_stopped", tenant_id=tenant_id, seat_id=seat_id, by=by, reason=why, kind=ending.kind)
    return True


def note_ending(ending: Ending, *, registry: Any = None) -> None:
    """Keep how a keep-awake ended for its chat, which shows the person one line on their return. Best effort: the
    stop stands when it cannot be kept (logged)."""
    try:
        _registry(registry).note_keep_awake_ended(ending.seat_id, ending.as_dict(), ttl_seconds=ENDING_KEEP_S)
    except Exception as exc:
        logger.warning("keep_awake_ending_not_kept", seat_id=ending.seat_id, kind=ending.kind,
                       error_type=type(exc).__name__, error=str(exc))


def endings(seat_ids: Iterable[str], *, registry: Any = None) -> Dict[str, Ending]:
    """How each of ``seat_ids``' last keep-awake ended, for those whose ending is still kept (a week)."""
    found: Dict[str, Ending] = {}
    for seat_id, raw in _registry(registry).keep_awake_endings(seat_ids).items():
        ending = Ending.from_dict(raw)
        if ending is not None:
            found[seat_id] = ending
    return found


def end_lapsed(tenant_id: str, registry: Any, seat_ids: Iterable[str], *, now: Optional[float] = None,
               tenant_valkey: bool = True) -> List[str]:
    """End the keep-awakes among ``seat_ids`` that reached their end time (their mark lapsed), each through ``stop``
    with ``LAPSED``; the ids ended. Reads the platform's marks only; ``tenant_valkey`` False while it sleeps."""
    at = time.time() if now is None else float(now)
    ended: List[str] = []
    for seat_id, mark in sorted(registry.keep_awake_marks(seat_ids).items()):
        if mark["until"] > at:
            continue
        stop(tenant_id, seat_id, by="platform", reason=LAPSED, strict=False, registry=registry, now=at,
             tenant_valkey=tenant_valkey)
        ended.append(seat_id)
    return ended


def end_all(tenant_id: str, *, by: str, reason: str, registry: Any = None) -> List[str]:
    """End every keep-awake of the tenant (it was disabled); the seat ids ended. Each writes its Audit row, and a
    row that cannot be written does not stop the end."""
    from motet.core.distributed.seats.roles import WORKSPACE_ROLE

    reg = _registry(registry)
    live = reg.kept_awake_until([r.seat_id for r in reg.list(tenant_id=tenant_id, role=WORKSPACE_ROLE)])
    for seat_id in sorted(live):
        stop(tenant_id, seat_id, by=by, reason=reason, strict=False, registry=reg)
    return sorted(live)


def note_hold(tenant_id: str, seat_id: str, hold_id: str, origin: Any, *, expires_at: Optional[float] = None) -> None:
    """A worker sent the workspace ``seat_id`` the hold ``hold_id`` and the seat took it: keep it for a renewal.

    ``origin`` (a ``HoldOrigin``) when the hold carries a sign-in to renew,
    with ``expires_at``, the earliest held sign-in's expiry it sent; None
    for one with nothing to renew, which clears the seat's entry (the seat
    no longer holds the one kept there). Best effort: logged on failure.
    """
    try:
        if origin is None:
            _client().hdel(holds_key(tenant_id), seat_id)
            return
        value = json.dumps(HeldHold(hold_id=hold_id, origin=origin.as_dict(), noted_at=time.time(),
                                    expires_at=float(expires_at or 0)).as_dict())
        _client().hset(holds_key(tenant_id), seat_id, value)
    except Exception as exc:  # the request's answer stands; a renewal then finds no hold, or the one before
        logger.warning("keep_awake_hold_not_recorded", tenant_id=tenant_id, seat_id=seat_id,
                       error_type=type(exc).__name__, error=str(exc))


#: Replace (ARGV[3]) or drop (ARGV[3] empty) a seat's kept hold only while the hold kept there is ARGV[2]: a
#: worker's newer hold, written between a renewal's read and its write, is never overwritten by the older one.
HOLD_CAS_SCRIPT = """
local raw = redis.call('HGET', KEYS[1], ARGV[1])
if not raw then return 0 end
local ok, held = pcall(cjson.decode, raw)
if not ok or type(held) ~= 'table' or held['hold_id'] ~= ARGV[2] then return 0 end
if ARGV[3] == '' then
  redis.call('HDEL', KEYS[1], ARGV[1])
else
  redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
end
return 1
"""


def renewed_hold(tenant_id: str, seat_id: str, held: HeldHold, *, expires_at: float,
                 now: Optional[float] = None) -> bool:
    """Record that the platform's renewal sent the hold ``held`` again, its earliest sign-in now expiring at
    ``expires_at``; False (nothing written) when the seat's kept hold is no longer ``held``. Raises when the
    tenant's Valkey cannot be written."""
    at = time.time() if now is None else float(now)
    value = json.dumps(HeldHold(hold_id=held.hold_id, origin=held.origin, noted_at=held.noted_at,
                                expires_at=float(expires_at), renewed_at=at).as_dict())
    return bool(_client().eval(HOLD_CAS_SCRIPT, 1, holds_key(tenant_id), seat_id, held.hold_id, value))


def drop_hold(tenant_id: str, seat_id: str, hold_id: str) -> bool:
    """Stop keeping the seat's hold while it is still ``hold_id`` (a renewal stops following it); whether it was
    dropped. Raises when the tenant's Valkey cannot be written."""
    return bool(_client().eval(HOLD_CAS_SCRIPT, 1, holds_key(tenant_id), seat_id, hold_id, ""))


def forget_holds(tenant_id: str, seat_ids: Iterable[str]) -> None:
    """Drop the holds of workspaces that are gone (discarded); raises when the tenant's Valkey cannot be written."""
    ids = list(seat_ids)
    if ids:
        _client().hdel(holds_key(tenant_id), *ids)


# --- the idle pass ---


def kept_running(registry: Any, seat_ids: Iterable[str], *, now: Optional[float] = None) -> Dict[str, float]:
    """Which of these workspace seats are kept awake now, to when: the platform's marks only (no tenant Valkey)."""
    kept: Dict[str, float] = registry.kept_awake_until(seat_ids, now=now)
    return kept


def sweep(tenant_id: str, registry: Any, seat_ids: Iterable[str], *, now: Optional[float] = None) -> List[str]:
    """End the keep-awakes among ``seat_ids`` (the tenant's running workspaces) that reached their end time, and those
    whose workspace's last call reported no program running; the ids ended. For a tenant whose Valkey is awake: reads
    its usage reports."""
    from motet.core.distributed.seats.workspace_usage import read_usage

    ids = list(seat_ids)
    ended = end_lapsed(tenant_id, registry, ids, now=now)
    kept = kept_running(registry, ids, now=now)
    if not kept:
        return ended
    reports = read_usage(tenant_id)
    for seat_id in sorted(kept):
        report = reports.get(seat_id)
        if report is not None and not report.running:
            stop(tenant_id, seat_id, by="platform", reason=NO_PROGRAM, strict=False, registry=registry, now=now)
            ended.append(seat_id)
    return ended


def _utc(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


__all__ = [
    "BY_ADMIN", "BY_PERSON", "CHOICES", "ENDING_KINDS", "FINISHED", "HOLD_CAS_SCRIPT", "LAPSED", "MIN_DURATION_S",
    "NO_PROGRAM", "TENANT_DISABLED", "Ending", "HeldHold", "KeepAwake", "KeepAwakeRefused", "KeepAwakeUnrecorded",
    "STARTED", "STOPPED", "UNTIL_FINISHED", "allowed", "cap_seconds", "drop_hold", "end_all", "end_lapsed",
    "ending_kind", "endings", "ends_at_for", "forget_holds", "get", "holds_key", "hours_text", "kept_running",
    "list_active", "note_ending", "note_hold", "record_key", "renewed_hold", "start", "stop", "sweep",
]
