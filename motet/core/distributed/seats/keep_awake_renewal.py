"""
Motet - Renewal of the sign-ins a kept-awake workspace holds: the platform's loop

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    A workspace's proxy holds the sign-ins a command brought it until they
    expire (Google's an hour). While its person keeps the workspace awake
    (``seats.keep_awake``) the rest of the tenant sleeps, so no command
    brings fresh ones. The platform renews them instead: ``renew_pass``
    runs on a platform worker every ``TICK_S`` (``imf.seats.keep_awake_renew``)
    and, for each kept-awake workspace, about ``REFRESH_AHEAD_S`` before
    the earliest held sign-in expires:

    - **checks** the hold. It is kept in the tenant's Valkey, which the
      tenant's worker seats write, so nothing in it is taken on its word
      (``_refusal``): its person must be the principal the API recorded on
      the platform's mark at the start (``by``, and ``kept_awake_by``) and
      the approver on the tenant's record; its project the mark's; its
      conversation the mark's (and the seat record's); its consumer and
      certificate authority the seat's own (the chat's or the person's own
      workspace's code, or the seat's bundle and skill); it names no
      schedule's fire; and each credential's proxy part is the one the
      platform would send now (the service's, or the installed bundle
      version's). A refused hold is never read, writes an Audit row
      (``workspace.keep_awake_hold_refused``) and is not followed;
    - **asks** the workspace first what runs and which hold it holds (a
      process ``list`` with no ``intercepts``, which changes nothing it
      holds; ``_probe``): no program running ends the keep-awake with
      nothing read, and another hold in force is not followed, so no
      person's sign-in is read or refreshed for a job that is over;
    - **reads** it again in-process (``workspace_entries.refresh_entries``):
      ``Lockbox.use`` with the hold's person, consumer and credentials, so
      consent, the project's setting, the organization's narrowing, the use
      and the conversation's owner still decide. A platform process reads
      the vault directly: no user grant is involved, and none is kept. Its
      authority is the person's keep-awake, so the audit rows name the
      keep-awake and its person (``keep_awake=<seat> keep_awake_by=<p>``)
      and no command: nothing of the hold's command, version or task is
      copied into them;
    - **pushes** it over the workspace's link (``lifecycle.running_workspace_link``:
      the host answers the link of a running workspace and never wakes
      one) on a process ``list`` that carries the hold's id and
      ``refresh``, which the seat takes only while that hold is in force.
      Just before the push it reads the platform's mark, its person and the
      link again, and pushes only while all three are unchanged;
    - **records** the expiry it sent with the hold (``keep_awake.renewed_hold``)
      and on the platform (``keep_awake_tried``), so neither a platform
      worker that restarts nor a write-back that fails reads and pushes
      again before it is due.

    **What ends renewal.** The person's or an admin's Stop, the end time,
    a discard of the workspace (each ends the keep-awake, and with it the
    renewal), the person disabled for user grants, and the organization's
    keep-awake setting turned off (both: the hold is sent with no value,
    which drops what the proxy holds, and not followed; the keep-awake
    itself is S1's to end). A disabled organization ends every keep-awake.
    Revoking the original command's root or grant chain does not: the
    renewal holds no grant.

    **Endings.** The seat answers no managed process running, before the
    read or after the push: the keep-awake ends (``keep_awake.stop``,
    ``FINISHED``). The seat answers
    another hold in force, or none: the renewal stops following this one
    (``keep_awake.drop_hold``) and the keep-awake runs to its end. A mark in
    force whose record in the tenant's Valkey is gone ends the keep-awake
    (``RECORD_LOST``). A host that does not answer the link, a read that
    fails and a push that is not answered are tried again, each try at least
    ``MIN_SPACING_S`` after the last and backing off to ``RETRY_MAX_S``,
    until the held sign-in has expired; then the hold is not followed.

    **A sleeping tenant Valkey.** The keep-awake's record, its hold and
    the Lockbox's use records live in the tenant's Valkey, which sleeps
    while only a kept-awake workspace runs. The pass reads an awake
    tenant's holds without waking it, and keeps when each is next due
    beside the platform's mark (``SeatRegistry.keep_awake_renewal``: a
    time, never a hold, an origin or a value). For a sleeping tenant it
    reads only that time, and a renewal that is due (about once a token's
    life) wakes the Valkey for the renewal and puts it back to sleep
    (``tenant_valkey_sleep.held_awake``, cause ``keep_awake_renewal``). Every
    try that wakes it moves that time on, whatever its outcome.

    **One pass's time.** A pass stops starting seats after
    ``PASS_BUDGET_S``, inside its job lease; the seats left are the next
    pass's (``deferred``).

Dependencies:
    - motet.core.distributed.seats.keep_awake: the record, the hold, ``stop``, the refused-hold Audit row, ``allowed``
    - motet.core.distributed.seats.registry: the marks, the approver, the project and the renewal's times
    - motet.core.distributed.seats.lifecycle: ``running_workspace_link``
    - motet.core.distributed.tenant_valkey_sleep: the asleep hint, ``held_awake``, ``is_asleep_error``
    - motet.core.execution.workspace_entries: ``refresh_entries``, the read; ``proxy_parts``
    - motet.core.execution.workspace_seat_client: ``_exchange``, one request over a link
    - motet.core.execution.workspace_refresh: ``REFRESH_AHEAD_S`` and ``earliest_expiry``
    - motet.core.bundles.seat_settings: the installed version of a skill workspace's bundle
    - motet.core.security.user_grant_revocations: ``principal_refusal``, a disabled person

Usage:
    from motet.core.distributed.seats.keep_awake_renewal import renew_pass

    renew_pass()                       # the platform job's pass: {"kept": 2, "outcomes": {...}, ...}
    renew_pass(now=t, backend=fake)    # a test

Notes:
    - No value, leaf key or account name is logged or kept here; a
      hold's origin names the person, the consumer and each credential's
      proxy part.
    - The renewal request records no usage: it is not a call of the
      person's, so it neither keeps the workspace "used" nor ensures one.
    - A record whose hold changes between the read and the write (a
      worker's newer hold) is never overwritten (``HOLD_CAS_SCRIPT``).
    - The probe and the push go over the link's proof (TLS 1.3 keyed on this life's
      secret, ``_exchange``): nothing, the values least of all, is sent
      before the seat proves it holds the secret, and nothing crosses in
      plaintext. A link that does not name the proof is not dialled, by the
      probe or the push: it counts as no link
      (``keep_awake_renewal_link_unproven``).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Any, Dict, Optional

import structlog

logger = structlog.get_logger(__name__)

#: How often the platform looks for a renewal that is due.
TICK_S = 30.0
#: The room a renewal's request has, in all: it runs nothing, but may wait for the link's turn behind a command.
REQUEST_TIMEOUT_S = 60.0
#: The renewal's hold on a tenant while it reaches its Valkey, and the wake's cause in the wake log.
WAKE_HOLDER = "keep_awake_renewal"
WAKE_CAUSE = "keep_awake_renewal"
#: Longer than one renewal takes (a wake, a read, a push).
HOLD_TTL_S = 300
#: The reason a keep-awake ends when its workspace runs no program any more.
FINISHED = "finished"
#: No two tries of one seat closer than this, whatever its hold says: a seat cannot make the platform read every pass.
MIN_SPACING_S = 60.0
#: The longest a try that did not renew waits for the next (it doubles from ``MIN_SPACING_S``).
RETRY_MAX_S = 900.0
#: A pass starts no seat after this long: one seat's try (a wake, a read, a push of ``REQUEST_TIMEOUT_S``) still
#: ends inside the job's 600 s lease.
PASS_BUDGET_S = 420.0

_RETRY = "retry"
_STOP = "stop"


@dataclass
class _Seat:
    """One kept-awake seat this pass looks at, with what the platform knows of it."""

    seat_id: str
    tenant_id: str
    record: Any
    until: float
    mark: Dict[str, Any]
    #: The last try before this pass's (``keep_awake_last_tried``).
    tried: Optional[Dict[str, Any]]
    now: float
    reg: Any
    #: Tries in a row that did not renew, this one counted.
    fails: int = 0


def _ahead() -> float:
    from motet.core.execution.workspace_refresh import REFRESH_AHEAD_S

    return REFRESH_AHEAD_S


def _spacing(fails: int) -> float:
    """How long after a try the next may be: ``MIN_SPACING_S``, doubling with each further try in a row that did not
    renew, up to ``RETRY_MAX_S``."""
    return min(RETRY_MAX_S, MIN_SPACING_S * (2 ** max(0, min(int(fails) - 1, 10))))


def _due_of(kept: Any, seat: _Seat) -> float:
    """When ``kept``'s hold is next due: ``REFRESH_AHEAD_S`` before its earliest sign-in expires (or the expiry the
    platform last sent for it, when its write-back failed), never sooner than the spacing after the last try; the
    keep-awake's end when it holds none to renew."""
    hold = getattr(kept, "hold", None)
    if hold is None or not hold.expires_at:
        return seat.until
    expires = float(hold.expires_at)
    tried = seat.tried
    if tried and tried["hold_id"] == hold.hold_id and tried["sent_expires_at"] > expires:
        expires = tried["sent_expires_at"]
    due = expires - _ahead()
    if tried:
        due = max(due, tried["at"] + _spacing(tried["fails"]))
    return min(due, seat.until)


def renew_pass(*, now: Optional[float] = None, registry: Any = None, backend: Any = None) -> Dict[str, Any]:
    """Renew every kept-awake workspace's hold that is due; what each seat came to.

    One seat's failure is logged and reported, moves that seat's next try
    on, and never stops the others. Seats left when the pass's time runs
    out are reported ``deferred``.
    """
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.tenant_valkey_sleep import asleep_tenants

    reg = registry or get_seat_registry()
    at = time.time() if now is None else float(now)
    began = time.monotonic()
    kept = reg.kept_awake_seats(now=at)
    report: Dict[str, Any] = {"kept": len(kept), "outcomes": {}, "errors": {}, "deferred": []}
    if not kept:
        return report
    known = reg.keep_awake_renewals(list(kept))
    tried = reg.keep_awake_last_tried(list(kept))
    marks = reg.keep_awake_marks(list(kept))
    asleep = asleep_tenants()
    for seat_id in sorted(kept, key=lambda sid: (known.get(sid, 0.0), sid)):
        if time.monotonic() - began > PASS_BUDGET_S:
            report["deferred"].append(seat_id)
            continue
        try:
            outcome = _seat(seat_id, kept[seat_id], known.get(seat_id), tried.get(seat_id), marks.get(seat_id) or {},
                            asleep, at, reg, backend)
        except Exception as exc:  # one seat's failure: its next try is moved on, and the others go on
            logger.error("keep_awake_renewal_failed", seat_id=seat_id, error=str(exc), error_type=type(exc).__name__,
                         exc_info=True)
            report["errors"][seat_id] = str(exc)
            previous = tried.get(seat_id) or {}
            fails = int(previous.get("fails") or 0) + 1
            reg.keep_awake_tried(seat_id, at=at, hold_id=str(previous.get("hold_id") or ""),
                                 sent_expires_at=float(previous.get("sent_expires_at") or 0), until=kept[seat_id],
                                 fails=fails)
            reg.keep_awake_renewal(seat_id, min(at + _spacing(fails), kept[seat_id]), until=kept[seat_id], now=at)
            continue
        report["outcomes"][seat_id] = outcome
    if report["deferred"]:
        logger.warning("keep_awake_renewal_pass_out_of_time", deferred=len(report["deferred"]),
                       budget_s=PASS_BUDGET_S)
    return report


def _seat(seat_id: str, until: float, known_due: Optional[float], tried: Optional[Dict[str, Any]],
          mark: Dict[str, Any], asleep: frozenset, now: float, reg: Any, backend: Any) -> str:
    """One kept-awake seat: whether its renewal is due, and the renewal when it is."""
    from motet.core.distributed.seats import keep_awake
    from motet.core.distributed.seats.registry import STATE_RUNNING
    from motet.core.distributed.seats.roles import WORKSPACE_ROLE
    from motet.core.distributed.tenant_keys import normalize_tenant_id
    from motet.core.distributed.tenant_valkey_sleep import is_asleep_error

    record = reg.get(seat_id)
    if record is None or record.role != WORKSPACE_ROLE:
        return "no_workspace"
    if record.state != STATE_RUNNING:
        # Released or starting: a release's quiesce dropped what the proxy held, and the next command brings it.
        return "not_running"
    seat = _Seat(seat_id=seat_id, tenant_id=normalize_tenant_id(record.tenant_id), record=record, until=until,
                 mark=mark, tried=tried, now=now, reg=reg)
    due = known_due
    found: Any = None
    if seat.tenant_id not in asleep:
        try:
            found = keep_awake.get(seat.tenant_id, seat_id, now=now, registry=reg)
        except Exception as exc:
            if not is_asleep_error(exc):
                raise
            logger.info("keep_awake_renewal_tenant_asleep", tenant_id=seat.tenant_id, seat_id=seat_id)
        else:
            if found is None:
                return _record_lost(seat)
            due = _due_of(found, seat)
            if due != known_due:
                reg.keep_awake_renewal(seat_id, due, until=until, now=now)
    if due is not None and due > now:
        return "not_due"
    if due is None and tried and now < tried["at"] + _spacing(tried["fails"]):
        return "not_due"
    link = _link(seat.tenant_id, seat_id, backend)
    if link is None:
        if due is not None and now >= due + _ahead():
            # The held sign-in has expired: a later command brings a fresh one.
            if found is not None and found.hold is not None:
                _drop_awake(seat.tenant_id, seat_id, found.hold.hold_id)
            reg.keep_awake_renewal(seat_id, until, until=until, now=now)
            logger.warning("keep_awake_renewal_link_lost", tenant_id=seat.tenant_id, seat_id=seat_id)
            return "link_lost"
        logger.warning("keep_awake_renewal_link_unavailable", tenant_id=seat.tenant_id, seat_id=seat_id)
        return "link_unavailable"
    from motet.core.distributed.tenant_valkey_sleep import held_awake

    # Counted as a try before the wake, so a try that ends any way but renewed (an error included) moves on.
    seat.fails = int((tried or {}).get("fails") or 0) + 1
    reg.keep_awake_tried(seat_id, at=now, hold_id=str((tried or {}).get("hold_id") or ""),
                         sent_expires_at=float((tried or {}).get("sent_expires_at") or 0), until=until,
                         fails=seat.fails)
    reg.keep_awake_renewal(seat_id, min(now + _spacing(seat.fails), until), until=until, now=now)
    with held_awake([seat.tenant_id], holder=WAKE_HOLDER, cause=WAKE_CAUSE, ttl_seconds=HOLD_TTL_S, registry=reg):
        return _renew(seat, link, backend)


def _record_lost(seat: _Seat) -> str:
    """The platform's mark is in force and the tenant's record is gone: end the keep-awake (its mark, with its
    reason and its Audit row), so nothing renews for it and nothing wakes for it again."""
    from motet.core.distributed.seats import keep_awake

    keep_awake.stop(seat.tenant_id, seat.seat_id, by="platform", reason=keep_awake.RECORD_LOST, strict=False,
                    registry=seat.reg, now=seat.now)
    logger.warning("keep_awake_renewal_record_lost", tenant_id=seat.tenant_id, seat_id=seat.seat_id)
    return "record_lost"


def _drop_awake(tenant_id: str, seat_id: str, hold_id: str) -> None:
    """Stop following ``hold_id`` in a tenant Valkey read awake this pass, without waking it: one that fell asleep
    meanwhile keeps it, and the registry's time keeps the pass from looking again until its Valkey is awake."""
    from motet.core.distributed.seats import keep_awake

    try:
        keep_awake.drop_hold(tenant_id, seat_id, hold_id)
    except Exception as exc:
        logger.warning("keep_awake_renewal_hold_not_dropped", tenant_id=tenant_id, seat_id=seat_id,
                       hold=hold_id[:8], error=str(exc), error_type=type(exc).__name__)


def _link(tenant_id: str, seat_id: str, backend: Any) -> Optional[Dict[str, Any]]:
    """The running workspace's link when it names the proof; None otherwise (never dialled: its values would go to
    it in plaintext)."""
    from motet.core.distributed.seats.lifecycle import running_workspace_link
    from motet.core.seat.link import LINK_PROOF

    link = running_workspace_link(tenant_id, seat_id, backend=backend)
    if not link:
        return None
    if link.get("proof") != LINK_PROOF:
        logger.warning("keep_awake_renewal_link_unproven", tenant_id=tenant_id, seat_id=seat_id,
                       proof=link.get("proof") or None)
        return None
    return dict(link)


def _refusal(seat: _Seat, kept: Any, origin: Any) -> str:
    """Why this hold is not the keep-awake's to renew; "" when it is.

    The hold is kept in the tenant's Valkey, which the tenant's seats
    write, so nothing in it is taken on its word. Each check is against
    what the platform wrote: the mark the API set at the start (its person,
    project and conversation), the seat's record (its bundle, skill, own
    workspace and conversation) and the service's or installed version's
    proxy parts.
    """
    from motet.core.distributed.seats.roles import OWN_WORKSPACE_SLOT_PREFIX
    from motet.core.distributed.tenant_keys import normalize_tenant_id
    from motet.core.security.lockbox_uses import bundle_consumer, code_consumer

    if normalize_tenant_id(origin.tenant_id) != seat.tenant_id:
        return "other_tenant"
    approver = seat.reg.kept_awake_by(seat.seat_id)
    if (not approver or approver != str(seat.mark.get("by") or "") or approver != kept.approved_by
            or approver != origin.person):
        return "other_person"
    project = str(seat.mark.get("project_id") or "")
    if not project or origin.project != project:
        return "other_project"
    if tuple(origin.fire or ("", "")) != ("", ""):
        return "a_schedule_fire"
    conversation = str(seat.mark.get("conversation_id") or "")
    fields = seat.record.fields or {}
    seat_conversation = str(fields.get("conversation_id") or "")
    if not conversation or origin.conversation_id != conversation or (
            seat_conversation and not seat_conversation.startswith(OWN_WORKSPACE_SLOT_PREFIX)
            and seat_conversation != conversation):
        return "other_conversation"
    bundle = str(fields.get("bundle_id") or "")
    own = str(fields.get("workspace_id") or "")
    if bundle:
        consumer, skill = bundle_consumer(bundle), True
        authority = f"skill:{seat_conversation}:{bundle}:{fields.get('skill_name') or ''}"
    else:
        consumer, skill = code_consumer(conversation_id=conversation, workspace_id=own), False
        authority = consumer
    if origin.skill != skill or origin.consumer != consumer or (origin.workspace_id or "") != ("" if bundle else own):
        return "other_consumer"
    if origin.workspace != authority:
        return "other_authority"
    return _parts_refusal(seat.tenant_id, origin, bundle)


def _installed(tenant_id: str, bundle: str) -> Any:
    """``(install, catalog)`` of the version of ``bundle`` the tenant runs (``seat_settings.installed_catalog``)."""
    from motet.core.bundles.seat_settings import installed_catalog
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return installed_catalog(get_sync_redis_client(), tenant_id, bundle)


def _parts_refusal(tenant_id: str, origin: Any, bundle: str) -> str:
    """"" when each credential the hold names goes where the platform would send it now: the service's proxy part
    for the agent's own code, the installed version's for a skill's scripts; ``parts_changed`` otherwise."""
    if bundle:
        from motet_sdk.exec_config import EntryCredential

        from motet.core.bundles.exec_approval import version_credentials

        _install, catalog = _installed(tenant_id, bundle)
        current = {(c.name, c.entry): c.part.as_dict() for c in (version_credentials(catalog) if catalog else ())
                   if isinstance(c, EntryCredential)}
    else:
        from motet.core.execution.workspace_entries import proxy_parts

        parts = proxy_parts(tenant_id)
        current = {(want.name, want.entry): parts[want.entry].as_dict() for want in origin.wanted
                   if want.entry in parts and want.name == want.entry}
    for want in origin.wanted:
        if current.get((want.name, want.entry)) != want.part.as_dict():
            return "parts_changed"
    return ""


def _clean_origin(seat: _Seat, origin: Any) -> Any:
    """The origin the renewal reads with: the checked person, consumer and credentials, the mark's conversation, and
    nothing of the hold's command (no task, command or version is copied into the audit rows)."""
    version = ""
    bundle = str((seat.record.fields or {}).get("bundle_id") or "")
    if bundle:
        install, _catalog = _installed(seat.tenant_id, bundle)
        version = str(getattr(install, "bundle_version", "") or "")
    return replace(origin, task_id="", command_id="", version=version,
                   conversation_id=str(seat.mark.get("conversation_id") or ""))


def _still_in_force(seat: _Seat, approver: str, link: Dict[str, Any], backend: Any) -> str:
    """"" while the keep-awake is in force with the same person and the workspace answers the same link, just before
    the push; why not otherwise."""
    if seat.seat_id not in seat.reg.kept_awake_until([seat.seat_id], now=seat.now):
        return "keep_awake_ended"
    if seat.reg.kept_awake_by(seat.seat_id) != approver:
        return "other_person"
    again = _link(seat.tenant_id, seat.seat_id, backend)
    if again is None or (again.get("host"), again.get("port"), again.get("secret"), again.get("proof")) != (
            link.get("host"), link.get("port"), link.get("secret"), link.get("proof")):
        return "link_changed"
    return ""


def _probe(seat: _Seat, held: Any, link: Dict[str, Any]) -> str:
    """Ask the workspace what runs and which hold it holds, before anything is read: "" to go on, else the outcome.

    A ``process list`` with no ``intercepts`` changes nothing the seat
    holds. No program running ends the keep-awake (``FINISHED``) with
    nothing read; another hold in force is no longer followed; a link that
    does not answer, or names no proof (never dialled), is tried again after
    the spacing.
    """
    from motet.core.distributed.seats import keep_awake
    from motet.core.execution.workspace_seat_client import _exchange
    from motet.core.seat.link import LINK_PROOF

    tenant_id, seat_id = seat.tenant_id, seat.seat_id
    if link.get("proof") != LINK_PROOF:
        # The push's rule: a link that names no proof is never dialled, the probe included; it counts as no link.
        logger.warning("keep_awake_renewal_link_unproven", tenant_id=tenant_id, seat_id=seat_id,
                       hold=held.hold_id[:8], proof=link.get("proof") or None, stage="probe")
        return _retry_or_stop(seat, held, "link_unproven")
    try:
        answer, _outputs = _exchange(link, {"type": "process", "action": "list"}, (), timeout_s=REQUEST_TIMEOUT_S,
                                     deadline_s=REQUEST_TIMEOUT_S)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("keep_awake_renewal_unreachable", tenant_id=tenant_id, seat_id=seat_id, hold=held.hold_id[:8],
                       error=str(exc), error_type=type(exc).__name__, stage="probe")
        return _retry_or_stop(seat, held, "unreachable")
    if answer.get("type") != "result":
        logger.warning("keep_awake_renewal_not_answered", tenant_id=tenant_id, seat_id=seat_id,
                       hold=held.hold_id[:8], message=str(answer.get("message") or "")[:200], stage="probe")
        return _retry_or_stop(seat, held, "not_answered")
    if not answer.get("running"):
        kept = keep_awake.get(tenant_id, seat_id, now=seat.now, registry=seat.reg)
        keep_awake.stop(tenant_id, seat_id, by="platform", reason=FINISHED,
                        conversation_id=kept.conversation_id if kept else "", strict=False, registry=seat.reg,
                        now=seat.now)
        keep_awake.drop_hold(tenant_id, seat_id, held.hold_id)
        logger.info("keep_awake_renewal_finished", tenant_id=tenant_id, seat_id=seat_id, hold=held.hold_id[:8],
                    stage="probe")
        return FINISHED
    if answer.get("hold") != held.hold_id:
        return _stop_following(seat, held.hold_id, "not_the_hold_in_force")
    return ""


def _renew(seat: _Seat, link: Dict[str, Any], backend: Any) -> str:
    """Check the hold, read it again and push it to the running workspace; with the tenant's Valkey awake and held."""
    from motet.core.distributed.seats import keep_awake
    from motet.core.execution.workspace_entries import refresh_entries
    from motet.core.execution.workspace_refresh import earliest_expiry
    from motet.core.execution.workspace_seat_client import _exchange
    from motet.core.security.user_grant_revocations import principal_refusal

    tenant_id, seat_id, now = seat.tenant_id, seat.seat_id, seat.now
    kept = keep_awake.get(tenant_id, seat_id, now=now, registry=seat.reg)
    if kept is None:
        return _record_lost(seat)
    held = kept.hold
    if held is None or not held.expires_at:
        return _settle(seat, None, _STOP, "no_hold")
    due = _due_of(kept, seat)
    if due > now:
        seat.reg.keep_awake_renewal(seat_id, due, until=seat.until, now=now)
        return "not_due"
    try:
        origin = held.hold_origin()
    except ValueError as exc:
        logger.warning("keep_awake_renewal_origin_unreadable", tenant_id=tenant_id, seat_id=seat_id, error=str(exc))
        return _refused(seat, kept, held, "origin_unreadable")
    refused = _refusal(seat, kept, origin)
    if refused:
        return _refused(seat, kept, held, refused)
    probed = _probe(seat, held, link)
    if probed:
        return probed
    no_value = ""
    if not keep_awake.allowed(tenant_id):
        no_value = "organization_setting_off"
    else:
        disabled = principal_refusal(tenant_id, origin.person)
        if disabled == "revocation_unknown":
            logger.warning("keep_awake_renewal_revocations_unknown", tenant_id=tenant_id, seat_id=seat_id)
            return _retry_or_stop(seat, held, "revocations_unknown")
        no_value = disabled or ""
    if no_value:
        logger.warning("keep_awake_renewal_no_value", tenant_id=tenant_id, seat_id=seat_id, hold=held.hold_id[:8],
                       reason=no_value)
    approver = kept.approved_by
    try:
        # With no person nothing is read: the hold goes with no value, which drops what the proxy holds.
        clean = _clean_origin(seat, origin)
        fresh = refresh_entries(replace(clean, person="") if no_value else clean, held.hold_id, keep_awake=seat_id,
                                keep_awake_by=approver)
    except Exception as exc:  # nothing is sent; tried again until the held sign-in expires
        logger.error("keep_awake_renewal_unreadable", tenant_id=tenant_id, seat_id=seat_id, hold=held.hold_id[:8],
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return _retry_or_stop(seat, held, "unreadable")
    changed = _still_in_force(seat, approver, link, backend)
    if changed:
        logger.warning("keep_awake_renewal_not_pushed", tenant_id=tenant_id, seat_id=seat_id, hold=held.hold_id[:8],
                       reason=changed)
        if changed == "link_changed":
            return _retry_or_stop(seat, held, changed)
        return _settle(seat, None, _STOP, changed)
    header = {"type": "process", "action": "list", "intercepts": fresh.intercepts}
    try:
        answer, _outputs = _exchange(link, header, (), timeout_s=REQUEST_TIMEOUT_S, deadline_s=REQUEST_TIMEOUT_S)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("keep_awake_renewal_unreachable", tenant_id=tenant_id, seat_id=seat_id, hold=held.hold_id[:8],
                       error=str(exc), error_type=type(exc).__name__)
        return _retry_or_stop(seat, held, "unreachable")
    if answer.get("type") != "result":
        logger.warning("keep_awake_renewal_not_answered", tenant_id=tenant_id, seat_id=seat_id,
                       hold=held.hold_id[:8], message=str(answer.get("message") or "")[:200])
        return _retry_or_stop(seat, held, "not_answered")
    if answer.get("hold") != held.hold_id:
        # Another request's hold is in force (or none, after a quiesce): this one is not renewed again.
        return _stop_following(seat, held.hold_id, "not_the_hold_in_force")
    if no_value:
        return _stop_following(seat, held.hold_id, no_value)
    if not answer.get("running"):
        keep_awake.stop(tenant_id, seat_id, by="platform", reason=FINISHED, conversation_id=kept.conversation_id,
                        strict=False, registry=seat.reg, now=now)
        keep_awake.drop_hold(tenant_id, seat_id, held.hold_id)
        logger.info("keep_awake_renewal_finished", tenant_id=tenant_id, seat_id=seat_id, hold=held.hold_id[:8])
        return FINISHED
    expires = earliest_expiry(fresh.intercepts.get("credentials") or [])
    if expires is None:
        # Consent withdrawn, an entry removed, a setting turned off: the value was dropped, nothing is left to renew.
        return _stop_following(seat, held.hold_id, "nothing_left_to_renew")
    if expires <= held.expires_at:
        logger.warning("keep_awake_renewal_not_renewed", tenant_id=tenant_id, seat_id=seat_id, hold=held.hold_id[:8])
        return _stop_following(seat, held.hold_id, "sign_in_not_renewed")
    # Sent and taken: kept on the platform first, so a write-back to the tenant's Valkey that fails is not followed by
    # another read and push before the new expiry is due.
    seat.reg.keep_awake_tried(seat_id, at=now, hold_id=held.hold_id, sent_expires_at=expires, until=seat.until)
    seat.reg.keep_awake_renewal(seat_id, min(max(expires - _ahead(), now + MIN_SPACING_S), seat.until),
                                until=seat.until, now=now)
    try:
        written = keep_awake.renewed_hold(tenant_id, seat_id, held, expires_at=expires, now=now)
    except Exception as exc:
        logger.error("keep_awake_renewal_write_back_failed", tenant_id=tenant_id, seat_id=seat_id,
                     hold=held.hold_id[:8], error=str(exc), error_type=type(exc).__name__)
        return "renewed_unrecorded"
    if not written:
        # A worker kept a newer hold meanwhile: a pass reads that one, not sooner than the spacing.
        logger.info("keep_awake_renewal_hold_replaced", tenant_id=tenant_id, seat_id=seat_id, hold=held.hold_id[:8])
        return "hold_replaced"
    logger.info("keep_awake_renewal_sent", tenant_id=tenant_id, seat_id=seat_id, hold=held.hold_id[:8],
                due_in_s=round(expires - _ahead() - now))
    return "renewed"


def _refused(seat: _Seat, kept: Any, held: Any, why: str) -> str:
    """A hold the keep-awake may not renew: never read, an Audit row for the organization, and not followed."""
    from motet.core.distributed.seats import keep_awake

    logger.warning("keep_awake_renewal_refused", tenant_id=seat.tenant_id, seat_id=seat.seat_id,
                   hold=held.hold_id[:8], reason=why)
    # Named by the platform's record of who started it: the tenant's record is what a forged hold may also change.
    approver = str(seat.mark.get("by") or "") or seat.reg.kept_awake_by(seat.seat_id)
    keep_awake.record_hold_refused(seat.tenant_id, seat.seat_id, approver=approver,
                                   conversation_id=str(seat.mark.get("conversation_id") or ""), hold_id=held.hold_id,
                                   why=why)
    return _stop_following(seat, held.hold_id, why)


def _retry_or_stop(seat: _Seat, held: Any, why: str) -> str:
    """A renewal that could not be made: tried again after the spacing while the held sign-in lasts, then not
    followed."""
    if seat.now < held.expires_at:
        return _settle(seat, held.hold_id, _RETRY, why)
    return _stop_following(seat, held.hold_id, f"{why}_expired")


def _settle(seat: _Seat, hold_id: Optional[str], how: str, why: str) -> str:
    """When the seat is next looked at after a try that did not renew: after the spacing to retry, at the
    keep-awake's end to stop."""
    due = min(seat.now + _spacing(max(seat.fails, 1)), seat.until) if how == _RETRY else seat.until
    seat.reg.keep_awake_renewal(seat.seat_id, due, until=seat.until, now=seat.now)
    return why


def _stop_following(seat: _Seat, hold_id: str, why: str) -> str:
    """Stop renewing ``hold_id`` (the keep-awake runs on to its end): drop it while it is the seat's kept hold, and
    look at the seat again only when a worker keeps a newer one (read while the tenant's Valkey is awake)."""
    from motet.core.distributed.seats import keep_awake

    keep_awake.drop_hold(seat.tenant_id, seat.seat_id, hold_id)
    logger.info("keep_awake_renewal_stopped", tenant_id=seat.tenant_id, seat_id=seat.seat_id, hold=hold_id[:8],
                reason=why)
    return _settle(seat, hold_id, _STOP, why)


__all__ = ["FINISHED", "HOLD_TTL_S", "MIN_SPACING_S", "PASS_BUDGET_S", "REQUEST_TIMEOUT_S", "RETRY_MAX_S", "TICK_S",
           "WAKE_CAUSE", "WAKE_HOLDER", "renew_pass"]
