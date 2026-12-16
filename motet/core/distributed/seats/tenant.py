"""
Motet - Tenant Seat Ensure

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Scale-from-zero seat orchestration for a provisioned tenant compute
    domain. On the Firecracker lifecycle backend, wakes a worker seat: a
    recorded tenant snapshot restores already claimed, otherwise a blank
    golden is restored and
    ``claim_tenant_worker`` is pinned at the new id. The Docker backend
    keeps no tenant shelf and no blank pool: it mints a container that
    comes up already assigned to the tenant. Optional ``MOTET_FC_HIBERNATE_ON_CLAIM`` hibernates a claimed blank
    into the tenant snapshot so the next ensure restores without reclaim.

    An MCP server seat starts on demand for one MCP instance
    (``ensure_mcp_server_seat``): a worker of the tenant asks for it at a
    call, and the seat serves its own stream link.

    Side seats start on demand for one component beside the Core seats: a
    tenant's bundle seats, its media seats (``ensure_media_seats``) and its
    one device broker seat (``ensure_device_broker_seat``), which holds the
    tenant's device links. Each is released with the tenant and drains in the
    roll. Media and the device broker are the on-demand roles of the role
    table (``ON_DEMAND_ROLES`` in ``motet.core.distributed.seats.roles``:
    component, seat ids, start sizing): one ensure, release and drain path
    serves both.

    Every start is one ``start_gated(backend, SeatStart(...))`` (the
    tenant's working state restored first when its Valkey lost it) and every
    release one ``release_on_backend``: ``hibernate_seat`` when the caller
    wants the seat's memory kept and its own host declares
    ``Capability.HIBERNATE``, else ``stop_seat``. The backend's answer carries the
    ``outcome`` (``hibernated``, ``stopped``, ``discarded``, ``busy``), which
    the release reports pass on as it came.

    For the roll after a deploy it takes one seat out of service without
    cutting its work: ``drain_worker_seat`` (out of routing, then the
    hibernate drains it) and ``drain_and_rewake_bundle_seat`` (drained,
    then started again on the host's build). ``discard_worker_seat`` stops a seat for good, its roster row
    and record with it.

Dependencies:
    - motet.core.distributed.seats.lifecycle: start/stamp
    - motet.core.distributed.seats.backends_firecracker: shelf
    - motet.core.tenancy.tenant_domains: domain record
    - motet.core.workers.concurrency_primitives: worker_sleep
    - motet.core.workers.sync_portal: portal_run_many (a tenant's seats started or released at once)
    - motet.core.distributed.tenant_roster: publish_now (routing sees a wake or release at once)
    - motet.core.distributed.seats.stack_disks: a workspace stack's disk before its start
    - motet.core.distributed.seats.workspace_tombstones: the deleted conversations no workspace is ensured for

Usage:
    from motet.core.distributed.seats.tenant import ensure_tenant_seat

    result = ensure_tenant_seat(
        tenant_id="acme",
        claim_blank=lambda worker_id, tid: motet.do(
            claim_tenant_worker,
            data=ClaimTenantWorkerData(tenant_id=tid),
            target_worker_id=worker_id,
        ),
    )
    drain_worker_seat("acme", "core_1a2b3c4d")        # the roll's drain of an old worker
    discard_worker_seat("core_5e6f7a8b")                   # a seat stopped for good
    fresh = ensure_workspace_seat(tenant_id="acme", conversation_id="", bundle_id="", skill_name="",
                                  image_stack="python-minimal", owner_seat_id="core_1a2b3c4d", call_id=command_id)
    discard_workspace_seat(seat_id=fresh["seat_id"], tenant_id="acme", generation=fresh["generation"])
    discard_conversation_workspaces(tenant_id="acme", conversation_ids=["conv-1"])  # a deleted conversation's
    discard_mcp_server_seat(seat_id="mcp_0a1b2c3d4e", tenant_id="acme")  # an MCP server seat, running or hibernated

Notes:
    - Runs on the lifecycle management worker. Claim is pinned at the
      blank seat; lifecycle actions stay on this process.
    - Every start, release, retire and roll here is one tenant's: it finds
      the tenant's seats in the tenant's own listing
      (``get_tenant_workers``: the unprefixed scope and the tenant's) and
      publishes that tenant's roster alone (``publish_now(...,
      tenant_id=...)``), so its cost does not grow with the fleet. A new
      seat's id is checked against the seat registry's record of it
      (``mint_tenant_seat_id``), not against a listing of every worker
    - ``ensure_bundle_seat`` starts (or wakes) a tenant's seats for one hosted
      bundle, as many as its install runs (``bundle_seat_ids``: index 0 is
      ``bundle_{sha10(tenant:bundle)}``, the rest hash their index in), side
      by side, from the bundle's pinned worker image, through
      ``start_seat``; each has its own warm snapshot, a seat on another pin
      is re-minted by the backend, one on the same pin kept, and seats past
      the count are retired (``retire_surplus_bundle_seats``). Bundle seats
      are not the tenant's worker seats: ``tenant_ready_seats`` and the
      already-seated check skip them, and they are released before the workers
      when the tenant is released.
    - A bundle seat's ensure, retire, release and roll drain take the seat's
      own lock, not the tenant's: a tenant's bundle seats wake in
      parallel, and a release of its workers does not hold a bundle wake
      back. A release skips a seat whose ensure is under way (``kept``).
    - A bundle seat's ensure that finds the seat running on its host but
      out of routing (no row, or not ready: a drain that failed part way)
      drains it the way the roll does and starts it again; a failed drain
      fails the ensure at once.
    - A Compose worker routed to a tenant is not a seat (no minted-seat
      stamp, not in the backend's ``running_seat_ids``): a release leaves it
      in routing. A leaving seat whose
      stop failed and that still runs goes back to ready.
    - A new worker seat mints ``core_{uuid8}``.
    - Set ``MOTET_FC_HIBERNATE_ON_CLAIM=1`` to quiesce a claimed blank
      into the tenant shelf after assignment settles. The ensure result
      then uses path ``claim_and_hibernate`` and the seat is not
      listening; the next ensure restores ``restore_tenant``.
    - An ensure publishes the roster groups before it returns and a
      release or side seat release publishes once the rows are retired: the seat
      writes its own rows, which do not signal the publisher, and the
      caller's next route must see the change.
    - A side seat release that finds commands its seat never read on the seat's
      stream (``unread_commands``: they arrived while it was released) wakes the
      seat again, which keeps its id and reads them; the result lists it
      under ``rewoken``. A tenant release reports such commands under
      ``stranded`` (a woken Firecracker tenant seat has a new id).
    - An ensure that fails after its seat started (no assignment, a claim
      that failed) stops that seat (``discard_worker_seat``), unless it was
      already running before the ensure.
    - ``ensure_workspace_seat`` on a pinned image stack's own image (no
      bundle image) first has the host export that stack's disk when this
      process has not seen it built (``stack_disks.ensure_stack_disk``); a
      start refused after a failed build names the build's error too.
    - The tenant's first seat is started once more, with a fresh id, when
      its guest died under the wake (``_seat_crashed``: the VMM exited before
      it listened, or the seat was lost while its claim was on the way); any
      other failure fails the ensure.
    - A release to zero hibernates one worker seat and discards the rest
      at once (``portal_run_many``); on a backend that cannot hibernate
      every leaving worker is discarded. It also terminates the tenant's
      worker seats the roster does not list (``unlisted_tenant_seats``: the
      seat registry records them running for the tenant and the host runs
      them); none of them is hibernated as the tenant's snapshot. ``ReleaseProgress`` tells the caller
      when every leaving seat has drained (its roster row retired by its own
      quiesce) or stopped, which is when the tenant's MCP server seats may go too.
    - One seat's release (``tenant_idle.release_seat``) runs the same paths
      with the seat named: ``release_tenant_seats(seat_id=...)`` (the last
      worker hibernates, another is stopped, a stop that would cut off a
      command is refused with ``SeatReleaseRefused``) and the side seat
      goes through ``release_side_seats`` with ``seat_id``.
    - A workspace's record holds ``accounts``: the Lockbox entries its
      code was given at its last ensure, by name (``ensure_accounts``
      reads them off the ensure's network; ``-`` once a seat that kept
      running has none again). An ensure of a workspace that has none
      writes nothing.
    - ``ensure_workspace_seat`` hands out only a link that names the
      link's proof (``link_proven``: ``proof: "tls-psk"`` and a secret); an
      answer without it fails the ensure (``LinkUnproven``, logged).
    - A fresh workspace (``ensure_workspace_seat(call_id=...)``) is keyed on
      ``call:<call_id>``, carries the call on its record, and goes with
      ``discard_workspace_seat``: under the seat's lock, after the
      generation check, through the backend's one ``discard_seat``. A
      release of a fresh workspace (a tenant's release, the roll) discards
      it instead of shelving it.
    - ``discard_conversation_workspaces`` discards every workspace of
      deleted conversations (its own, each skill's, a fresh one of a call
      in it) through the same discard, after their tombstones are written.
      ``ensure_workspace_seat`` refuses a tombstoned conversation under the
      seat's lock, so no workspace outlives the delete that raced it. A
      person's own workspace attached to one is detached, not discarded.
    - A discarded kept workspace ends its keep-awake (``seats.keep_awake``):
      the platform's mark goes, and its hold with its usage report.
      It also discards the tenant's MCP server seats whose instance key
      names one of them (``:conversation:{id}``), running or hibernated,
      with their warm snapshots (``discard_mcp_server_seat``: under the
      seat's lock, through the backend's ``discard_seat``); a failure is
      logged and named in the report's ``errors``.
    - A person's own workspace (``ensure_workspace_seat(workspace_id=...)``)
      is keyed on ``own:<workspace_id>``, runs at its record's size, and is
      refused under the seat's lock once its record is gone
      (``OwnWorkspaceDeleted``). ``require_workspace_storage`` is the one
      storage check, for a new seat and for a new own workspace.
    - The ensures of seats started on demand (an MCP server seat, a
      workspace, a tools package's extra bundle seats) take
      ``seat_budget.budget_claim`` under the seat's own lock, so the
      organization's running seats stay within its seat budget; a refused
      extra bundle seat is reported in the ensure's ``errors``.
    - A kept workspace or tenant Valkey hibernated with its memory
      (``holds_memory_file``: its volume's warm version) loses it through
      ``drop_memory_file``: under the seat's lock the host forgets that
      version and keeps the volume, and the record is ``stopped``.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, NamedTuple, Optional, Set, Tuple

import structlog

from motet.core.bundles.hosting import bundle_disk_name
from motet.core.distributed.seats.backends import (
    OUTCOME_DISCARDED, OUTCOME_HIBERNATED, OUTCOME_STOPPED, OUTCOMES, Capability, SeatStart,
)
from motet.core.distributed.seats.lifecycle import gate_tenant_records, start_gated
from motet.core.distributed.seats.roles import (  # noqa: F401  (re-exported for callers and tests)
    CONVERSATION_WORKSPACE_CLASS,
    volume_for,
    DEVICE_BROKER,
    ENV_MAX_MEDIA_SEATS,
    ENV_MEDIA_SEAT_JOBS,
    FRESH_WORKSPACE_SLOT_PREFIX,
    OWN_WORKSPACE_SLOT_PREFIX,
    MCP_SERVER_ROLE,
    MEDIA,
    ON_DEMAND_ROLES,
    WORKER_ROLE,
    WORKSPACE_ROLE,
    SIDE_RELEASE_ROLES,
    SKILL_WORKSPACE_CLASS,
    SeatRoleSpec,
    VALKEY_DEFAULT_CLASS,
    VALKEY_SEAT_ROLE,
    device_broker_seat_id,
    is_fresh_workspace,
    max_media_seats_per_tenant,
    own_workspace_id,
    media_seat_ids,
    media_seat_jobs,
    valkey_seat_id,
)
from motet.core.distributed.tenant_roster import publish_now
from motet.core.distributed.command_reclaim import unread_commands
from motet.core.workers.concurrency_primitives import WorkerLock, worker_sleep
from motet.core.workers.sync_portal import portal_run_many
from motet.core.utils.env import env_flag, env_int
from motet.core.distributed.tenant_keys import PLATFORM_TENANT_ID, normalize_tenant_id, scoped_lock_key

logger = structlog.get_logger(__name__)


ClaimBlank = Callable[[str, str], Dict[str, Any]]

_RESERVED_ASSIGNMENTS = frozenset({"unassigned", "platform"})
_READY_STATES = frozenset({"ready", "accepting", "busy", "starting", "warming"})
_ROUTABLE_STATES = frozenset({"ready", "accepting", "busy"})


def _hibernate_on_claim_enabled() -> bool:
    """True when claimed blanks should be hibernated after ensure."""
    return env_flag("MOTET_FC_HIBERNATE_ON_CLAIM")


def _maybe_hibernate_after_claim(
    backend: Any,
    *,
    worker_id: str,
    tenant_id: str,
) -> Optional[Dict[str, Any]]:
    """Quiesce a claimed Firecracker seat into the tenant shelf when enabled.

    Returns the hibernate result when a successful shelf write happened,
    otherwise None (flag off). Raises when hibernate is requested and fails.
    """
    if not _hibernate_on_claim_enabled():
        return None
    if not _can_hibernate(backend, worker_id):
        raise RuntimeError(
            "MOTET_FC_HIBERNATE_ON_CLAIM is set but the lifecycle backend "
            "cannot hibernate a seat (no Capability.HIBERNATE)"
        )
    result: Dict[str, Any] = backend.hibernate_seat(worker_id, tenant_id)
    if result.get("outcome") != OUTCOME_HIBERNATED:
        raise RuntimeError(
            result.get("error")
            or f"Failed to hibernate claimed seat {worker_id} for {tenant_id}"
        )
    logger.info(
        "ensure_tenant_seat_hibernated_after_claim",
        tenant_id=tenant_id,
        worker_id=worker_id,
        snapshot_id=result.get("snapshot_id"),
    )
    return result


def mint_tenant_seat_id(existing_ids: Optional[Iterable[str]] = None) -> str:
    """Mint a cloud worker id for a new seat (``core_{uuid8}``) that no seat has.

    Placement stays ``core_``. Backend is the readiness stamp, not the id.
    An id is taken when the seat registry has a record of it (every seat
    the platform starts has one, running or released) or it is among
    ``existing_ids`` (ids the caller is about to use and has not recorded
    yet). One registry read a candidate: a start does not list the fleet's
    workers to rule out a clash among 2^32. A registry that cannot be read
    leaves the candidate as it is, with a warning.
    """
    taken: Set[str] = {str(item) for item in (existing_ids or ()) if item}
    for _ in range(8):
        candidate = f"core_{uuid.uuid4().hex[:8]}"
        if candidate not in taken and not _seat_recorded(candidate):
            return candidate
    return f"core_{uuid.uuid4().hex}"


def _seat_recorded(seat_id: str) -> bool:
    """Whether the seat registry has a record under ``seat_id``; False (logged) when it cannot be read."""
    from motet.core.distributed.seats.registry import get_seat_registry

    try:
        return get_seat_registry().get(seat_id) is not None
    except Exception as exc:
        logger.warning("tenant_seat_id_check_failed", seat_id=seat_id, error=str(exc))
        return False


# --- Backend capabilities ------------------------------------------------
#
# Seat orchestration asks a lifecycle backend what it *can do*, never what it
# *is* (``Capability`` in ``backends``). The release question is whether the
# seat's own host can keep its memory (``Capability.HIBERNATE``); the worker
# set's is whether the backend keeps a tenant shelf at all.


def _hibernates(backend: Any) -> bool:
    """Whether the backend keeps a tenant shelf of hibernated versions (``Capability.HIBERNATE``)."""
    return Capability.HIBERNATE in backend.capabilities


def _can_hibernate(backend: Any, seat_id: str) -> bool:
    """Whether the host that runs ``seat_id`` can keep its memory (``Capability.HIBERNATE``; a fleet asks that host)."""
    return Capability.HIBERNATE in backend.seat_capabilities(seat_id)


def release_on_backend(
    backend: Any, seat_id: str, tenant_id: str, *, keep_memory: bool = True, force: bool = False,
    quiesce_wait_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Release one seat on its backend; the answer's ``outcome`` is what happened, as the backend says.

    ``hibernate_seat`` when the caller wants its memory kept
    (``keep_memory``) and the seat's own host declares
    ``Capability.HIBERNATE``; otherwise ``stop_seat``, which stops a seat
    with a named volume and discards any other. ``force`` is a tenant
    Valkey's gateway's; ``quiesce_wait_seconds`` shortens a hibernate's wait
    for the guest. Raises nothing the backend does not.
    """
    if keep_memory and _can_hibernate(backend, seat_id):
        if quiesce_wait_seconds is None:
            return dict(backend.hibernate_seat(seat_id, tenant_id, force=force))
        return dict(backend.hibernate_seat(seat_id, tenant_id, force=force, quiesce_wait_seconds=quiesce_wait_seconds))
    return dict(backend.stop_seat(seat_id, tenant_id=tenant_id, force=force))


def answer_outcome(answer: Dict[str, Any], seat_id: str) -> str:
    """What a successful backend answer says happened to ``seat_id`` (``hibernated``, ``stopped``, ``discarded``, ``busy``).

    Every backend answer names its ``outcome``. One that names none is
    logged and read as ``discarded``: the backend said nothing was kept.
    A failed answer has no outcome; callers read ``success`` first.
    """
    outcome = str(answer.get("outcome") or "")
    if outcome in OUTCOMES:
        return outcome
    logger.warning("seat_answer_without_outcome", seat_id=seat_id, outcome=outcome or None,
                   note=answer.get("note"), method=answer.get("method"))
    return OUTCOME_DISCARDED


def _backend_name(backend: Any) -> str:
    """Short name for whichever backend started a seat, for the result dict."""
    name = type(backend).__name__.replace("SeatBackend", "").strip()
    return name.lower() or "unknown"


def _assignment_of(info: Any) -> Optional[str]:
    if info is None:
        return None
    assigned = getattr(info, "assigned_tenant_id", None)
    if assigned is None or assigned == "" or assigned == "None":
        return None
    return str(assigned)


def _state_value(info: Any) -> str:
    state = getattr(info, "state", None)
    if state is None:
        return ""
    return getattr(state, "value", str(state))


_POLL_INITIAL_SECONDS = 0.2
_POLL_MAX_SECONDS = 2.0
_POLL_GROWTH = 1.5


def _poll_sleep(delay: float, deadline: float) -> float:
    """Sleep up to ``delay`` without overshooting ``deadline``; return the next delay.

    Seat readiness is Redis state written by another process, and
    ``worker_readiness`` publishes no event, so there is nothing for a
    continuation to park on — these waits poll. Backoff keeps the common
    fast path fast while cutting round trips on a slow boot: a full 90s
    wait costs ~49 reads instead of ~225 at a flat 0.4s.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return delay
    worker_sleep(min(delay, remaining))
    return min(delay * _POLL_GROWTH, _POLL_MAX_SECONDS)


def _routable(info: Any) -> bool:
    """Whether a roster row takes work (ready, accepting or busy); no row does not."""
    return info is not None and _state_value(info) in _ROUTABLE_STATES


def _wait_for_ready(
    worker_id: str,
    *,
    timeout_seconds: float = 90.0,
) -> Any:
    """Block until the seat is routable (ready/accepting/busy)."""
    from motet.core.distributed.worker_readiness import get_readiness_service

    deadline = time.monotonic() + timeout_seconds
    last = None
    delay = _POLL_INITIAL_SECONDS
    while time.monotonic() < deadline:
        last = get_readiness_service().get_worker_info(worker_id)
        if _routable(last):
            return last
        delay = _poll_sleep(delay, deadline)
    raise RuntimeError(
        f"Worker {worker_id} did not become ready "
        f"within {int(timeout_seconds)}s "
        f"(last_state={_state_value(last)!r})"
    )


def _wait_for_assignment(
    worker_id: str,
    expected: str,
    *,
    timeout_seconds: float = 90.0,
) -> Any:
    from motet.core.distributed.worker_readiness import get_readiness_service

    deadline = time.monotonic() + timeout_seconds
    last = None
    delay = _POLL_INITIAL_SECONDS
    while time.monotonic() < deadline:
        last = get_readiness_service().get_worker_info(worker_id)
        if last is not None and _assignment_of(last) == expected:
            return last
        delay = _poll_sleep(delay, deadline)
    raise RuntimeError(
        f"Worker {worker_id} did not advertise assigned_tenant_id={expected!r} "
        f"within {int(timeout_seconds)}s "
        f"(last={_assignment_of(last)!r})"
    )


# A seat whose guest died under its wake: its VMM exited before the guest
# listened (the host agent's answer), or the seat was lost or left routing
# while its claim was on the way.
_SEAT_CRASH_MARKERS = (
    "vmm exited",
    "was lost before the command finished",
    "left routing before the command was delivered",
)


def _seat_crashed(error: Any) -> bool:
    """True when a wake failed because its seat's guest died, which a fresh seat retries."""
    text = str(error or "").lower()
    return any(marker in text for marker in _SEAT_CRASH_MARKERS)


_SNAPSHOT_MISSING_MARKERS = ("is not on this host's shelf", "no such snapshot", "not found on shelf")


def _snapshot_missing(error: Any) -> bool:
    """True when a start failed because the snapshot it named is not on the host."""
    text = str(error or "").lower()
    return any(marker in text for marker in _SNAPSHOT_MISSING_MARKERS)


def _forget_tenant_snapshot(backend: Any, tenant_id: str) -> None:
    """Clear a tenant's recorded worker shelf handle; the next hibernate writes a new one."""
    try:
        backend.forget_tenant_snapshot(tenant_id)
    except Exception as e:
        logger.warning("tenant_shelf_handle_clear_failed", tenant_id=tenant_id, error=str(e))


def _find_existing_seat(
    tenant_id: str,
    worker_id: Optional[str],
) -> Optional[Any]:
    from motet.core.distributed.worker_readiness import get_readiness_service

    from motet.core.distributed.worker_tenancy import MISMATCH, routing_tenant

    readiness = get_readiness_service()
    if worker_id:
        info = readiness.get_worker_info(worker_id)
        if info is None:
            return None
        assigned = routing_tenant(worker_id, _assignment_of(info))
        if assigned == tenant_id:
            return info
        if assigned and assigned != MISMATCH and assigned not in _RESERVED_ASSIGNMENTS:
            raise RuntimeError(
                f"Worker {worker_id} is assigned to tenant {assigned!r}, "
                f"not {tenant_id!r}"
            )
        return None

    # The tenant's own workers, not the fleet's: a start reads two scopes however many tenants are awake.
    workers = readiness.get_tenant_workers(tenant_id)
    trusted = _trusted_assignments(workers)
    for wid, info in workers.items():
        if trusted.get(wid) != tenant_id or _is_side_seat(info):
            continue
        if _state_value(info) in _READY_STATES:
            return info
    return None


def _is_side_seat(info: Any) -> bool:
    """A roster row of a side seat (it serves a bundle, media or devices): never one of the tenant's Core seats."""
    from motet.core.workers.components import BUNDLE_PREFIX, DEVICE, MEDIA

    return any(c in (MEDIA, DEVICE) or c.startswith(BUNDLE_PREFIX) for c in (getattr(info, "serves", None) or ()))


def _trusted_assignments(workers: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """Each roster worker's tenant as routing sees it: the seat registry's where it has a record."""
    from motet.core.distributed.worker_tenancy import routing_tenants

    return routing_tenants({wid: _assignment_of(info) for wid, info in workers.items()})


def _retire_blank_stream(seat_id: str, tenant_id: str) -> None:
    """Carry a claimed seat's late blank-stream entries to its tenant stream (best-effort; logged when it fails)."""
    from motet.core.workers.taskiq_app import retire_blank_stream

    try:
        retire_blank_stream(seat_id, tenant_id)
    except Exception as exc:
        logger.warning("ensure_tenant_seat_blank_stream_retire_failed", worker_id=seat_id, tenant_id=tenant_id,
                       error=str(exc), error_type=type(exc).__name__)


def _find_blank_to_claim(worker_id: Optional[str]) -> Optional[str]:
    from motet.core.distributed.worker_readiness import get_readiness_service

    readiness = get_readiness_service()
    running = _UNSET  # host shelf, fetched once and only if a candidate needs it

    def _alive(info: Any) -> bool:
        nonlocal running
        if running is _UNSET:
            running = _running_seat_ids()
        if str(getattr(info, "lifecycle_backend", "") or "") != "firecracker":
            # On a Firecracker deployment a claimable blank is a seat the
            # host is running. An unstamped row it is not running (a golden
            # boot's registration, a seat started outside the lifecycle
            # service) is skipped, not removed: it may be a worker this
            # backend does not own.
            if running is not None and str(info.worker_id) not in running:
                logger.warning("ensure_tenant_seat_blank_not_on_host", worker_id=info.worker_id)
                return False
            return True
        if _is_ghost_seat(info, running=running):
            # A claim sent to a seat the host is not running waits out the
            # whole command timeout (8 minutes on dev-ec2).
            logger.warning("ensure_tenant_seat_ghost_row_removed", worker_id=info.worker_id)
            readiness.remove_worker(info.worker_id)
            return False
        return True

    if worker_id:
        info = readiness.get_worker_info(worker_id)
        if info is not None and _assignment_of(info) == "unassigned" and _alive(info):
            return worker_id
        return None
    # A blank is no tenant's yet: its row is among the unprefixed ones.
    for wid, info in readiness.get_tenant_workers(None).items():
        if _assignment_of(info) == "unassigned" and _alive(info):
            return wid
    return None


_UNSET: Any = object()


def _running_seat_ids() -> Optional[set]:
    """Seat ids the Firecracker host is running, or None when it cannot say."""
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    ids = get_lifecycle_service()._backend.running_seat_ids()
    return set(ids) if ids is not None else None


def _is_minted_seat_stamp(value: Any) -> bool:
    """True when this lifecycle stamp came from a minted seat.

    ``_stamp_lifecycle`` records the lifecycle *method*, not a backend name,
    so Firecracker lands as ``firecracker`` while a Docker seat lands as
    ``docker_run`` / ``docker_start`` / ``docker_running`` depending on how it
    came up. A plain Compose worker has no stamp at all, which is what keeps
    it out of ghost reconciliation: its row outliving a restart is normal.
    """
    v = str(value or "").strip().lower()
    return v == "firecracker" or v.startswith("docker")


def _is_static_worker(info: Any, running: Any) -> bool:
    """True for a worker that is not a seat: a Compose service's worker.

    It carries no minted-seat stamp and the seat backend does not run it
    (``running`` is ``running_seat_ids()``). A release cannot stop it, so it
    never leaves routing. When the host cannot say what it runs (None),
    every worker counts as a seat.
    """
    if running is None or _is_minted_seat_stamp(getattr(info, "lifecycle_backend", "")):
        return False
    return str(info.worker_id) not in running


def static_tenant_workers(workers: Dict[str, Any], tenant_id: str, *, running: Any = _UNSET) -> List[str]:
    """The ready workers routed to ``tenant_id`` that are not seats (``_is_static_worker``)."""
    if running is _UNSET:
        running = _running_seat_ids()
    trusted = _trusted_assignments(workers)
    return sorted(
        str(info.worker_id)
        for wid, info in workers.items()
        if trusted.get(wid) == tenant_id
        and _state_value(info) in _READY_STATES
        and not _is_side_seat(info)
        and _is_static_worker(info, running)
    )


def _is_ghost_seat(info: Any, *, running: Any = _UNSET) -> bool:
    """True when a minted seat's roster row outlived the seat itself.

    A Firecracker seat's VM can be gone from its host; a Docker seat's
    container can be destroyed or swept by ``compose down``. Either way the
    readiness row survives until its heartbeat expires, and a stale row is
    worse than no row: ``ensure_tenant_seat`` hands it back as
    ``already_seated`` and routes work at something that no longer exists.
    """
    if not _is_minted_seat_stamp(getattr(info, "lifecycle_backend", "")):
        return False
    if running is _UNSET:
        running = _running_seat_ids()
    if running is None:
        return False  # cannot tell: keep trusting the roster
    return str(info.worker_id) not in running


def _stamp(worker_id: str, result: Dict[str, Any]) -> None:
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.worker_readiness import get_readiness_service

    # Only worker seats are stamped here.
    readiness = get_readiness_service()
    # A seat just started is a blank until it is claimed.
    if readiness.get_worker_info(worker_id) is None:
        readiness.register_worker(worker_id, serves=[], implements=[], tenant_id="unassigned")
    get_lifecycle_service()._stamp_lifecycle(worker_id, result)


SEAT_LOCK_CLIENT_ID = "tenant_seat"
# The platform's seat locks: a tenant's worker-seat ensure, and one linked seat's ensure and release.
SEAT_ENSURE_LOCK_PREFIX = scoped_lock_key(None, "seats:ensure:")
SEAT_LOCK_PREFIX = scoped_lock_key(None, "seats:lock:")
_SEAT_LOCK_POLL_S = 0.5


# An MCP server or workspace seat's ensure or release: seconds (p95 8 s and
# 23 s on dev), so a second waits for the first rather than fail.
_LINKED_SEAT_LOCK_WAIT_S = 120.0
_LINKED_SEAT_LOCK_TTL_S = 300


def _acquire_seat_lock(tenant_id: str, ttl_seconds: int) -> Any:
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync
    from motet.core.workers.platform_member import seat_lock_holder

    # On a platform member the lock names the member, so a member taking
    # over can drop the locks a lost one held.
    return acquire_distributed_lock_sync(
        SEAT_LOCK_CLIENT_ID, tenant_seat_lock_key(tenant_id), lock_value=seat_lock_holder(), ttl_seconds=ttl_seconds
    )


def tenant_seat_lock_key(tenant_id: str) -> str:
    """The platform's lock on one tenant's worker-seat ensure (``lock:platform:seats:ensure:{tenant}``)."""
    return f"{SEAT_ENSURE_LOCK_PREFIX}{tenant_id}"


def seat_lock_key(seat_id: str) -> str:
    """The lock one bundle, MCP server or workspace seat's ensure and release take (``lock:platform:seats:lock:{seat}``)."""
    return f"{SEAT_LOCK_PREFIX}{seat_id}"


def _acquire_one_seat_lock(seat_id: str, ttl_seconds: int) -> Any:
    from motet.core.distributed.redis_manager import acquire_distributed_lock_sync
    from motet.core.workers.platform_member import seat_lock_holder

    return acquire_distributed_lock_sync(
        SEAT_LOCK_CLIENT_ID, seat_lock_key(seat_id), lock_value=seat_lock_holder(), ttl_seconds=ttl_seconds
    )


class ConversationDeleted(RuntimeError):
    """A workspace was asked for a conversation that was deleted (its tombstone is written)."""


class WorkspaceStorageFull(RuntimeError):
    """A new kept workspace was asked for while the tenant's kept workspaces use all of its workspace storage."""


class OwnWorkspaceDeleted(RuntimeError):
    """A person's own workspace was asked for after its record was deleted (by its owner, or retired)."""


class SeatLockBusy(RuntimeError):
    """Another change to the tenant (or to the seat) held the seat lock past the wait."""


class SeatReleaseRefused(RuntimeError):
    """A release of one seat that its role's rules refuse now (it is busy, or what depends on it still runs)."""


class _TenantSeatLock:
    """Serialize a tenant's seat decisions (Redis SET NX): per tenant, or per seat with ``seat_id``.

    Two concurrent ensures for one tenant would both miss the seated check,
    both restore a blank and both claim: two seats where one was asked
    for. The second caller waits for the first
    (up to ``wait_seconds``) and then sees its result through the
    already-seated path. A bundle, MCP server or workspace seat's ensure and
    release take the seat's own lock instead (``seat_id``): what races there
    is one seat (two ensures both reserving it, a release hibernating what
    an ensure just woke), and a tenant's bundle and MCP server seats start
    in parallel without waiting behind the tenant's release. A lock still
    busy after ``wait_seconds`` raises ``SeatLockBusy``.
    """

    def __init__(self, tenant_id: str, *, wait_seconds: float, ttl_seconds: int, seat_id: str = "") -> None:
        self.tenant_id = tenant_id
        self.seat_id = seat_id
        self.wait_seconds = wait_seconds
        self.ttl_seconds = ttl_seconds
        self._lock: Any = None

    def __enter__(self) -> "_TenantSeatLock":
        deadline = time.monotonic() + max(self.wait_seconds, 0.0)
        while True:
            if self.seat_id:
                self._lock = _acquire_one_seat_lock(self.seat_id, self.ttl_seconds)
            else:
                self._lock = _acquire_seat_lock(self.tenant_id, self.ttl_seconds)
            if self._lock is not None:
                return self
            if time.monotonic() >= deadline:
                what = f"seat {self.seat_id!r} of {self.tenant_id!r}" if self.seat_id else f"ensure_tenant_seat for {self.tenant_id!r}"
                raise SeatLockBusy(
                    f"a change to {what} is already in "
                    f"progress elsewhere (waited {self.wait_seconds:.0f}s); retry"
                )
            worker_sleep(_SEAT_LOCK_POLL_S)

    def __exit__(self, *_exc: Any) -> None:
        lock, self._lock = self._lock, None
        if lock is None:
            return
        try:
            lock.release_sync()
        except Exception as exc:
            logger.warning(
                "ensure_tenant_seat_lock_release_failed",
                tenant_id=self.tenant_id,
                error=str(exc),
            )


@contextmanager
def _seat_lock_if_free(tenant_id: str, seat_id: str) -> Iterator[bool]:
    """The seat's own lock if no one holds it: yields True holding it, False (and holds nothing) when busy."""
    lock = _TenantSeatLock(tenant_id, seat_id=seat_id, wait_seconds=0.0, ttl_seconds=_LINKED_SEAT_LOCK_TTL_S)
    try:
        lock.__enter__()
    except SeatLockBusy:
        yield False
        return
    try:
        yield True
    finally:
        lock.__exit__(None, None, None)



def _tenant_domain(tenant_id: str) -> Any:
    """``tenant_id``'s domain record as a seat start reads it, or None when the tenant is not provisioned.

    The record is in the tenant's own Valkey, and reading it is a seat
    start's first read of that Valkey, which waits while a sleeping one
    wakes. So the wake is asked for first (``request_wake_if_asleep``: the
    Valkey wakes beside the seat, and the read waits on a wake already
    under way), and the read is portal-aware: on a worker's loop the wait
    leaves the loop to the other seat starts. On a blocking client every
    start on the worker waited with it, one after another (measured on
    dev-ovh on 2026-11-18: about 0.4 s a tenant, two thirds of a burst's
    blocked time). Every seat start in this module reads the domain here.
    """
    from motet.core.distributed.redis_manager import get_portal_redis_client
    from motet.core.distributed.tenant_valkey_sleep import request_wake_if_asleep
    from motet.core.tenancy.tenant_domains import REDIS_CLIENT_ID, TenantDomainRegistry

    request_wake_if_asleep(tenant_id)
    return TenantDomainRegistry(get_portal_redis_client(REDIS_CLIENT_ID)).get_domain(tenant_id)


def ensure_tenant_seat(
    *,
    tenant_id: str,
    worker_id: Optional[str] = None,
    requested_by: Optional[str] = None,
    claim_blank: Optional[ClaimBlank] = None,
    wait_timeout_seconds: float = 90.0,
) -> Dict[str, Any]:
    """Wake or claim one worker seat for a provisioned tenant domain.

    Calls for one tenant are serialized (``_TenantSeatLock``). Every start
    goes through ``_start_seat``, which restores the tenant's working state
    first when its Valkey lost it.
    """
    tid = normalize_tenant_id(tenant_id)
    domain = _tenant_domain(tid)
    if domain is None:
        raise RuntimeError(
            f"Tenant {tid!r} has no compute domain; provision it before "
            "ensuring a seat"
        )
    _ensure_shared_bundles(tid)
    # Lock TTL outlives the slowest path (restore + claim + optional
    # hibernate) so a crashed caller cannot wedge the tenant for long.
    with _TenantSeatLock(
        tid,
        wait_seconds=wait_timeout_seconds,
        ttl_seconds=int(wait_timeout_seconds * 3) + 60,
    ):
        if worker_id:
            # The caller asked for one particular seat.
            result = _ensure_tenant_seat_locked(
                tid=tid,
                domain=domain,
                worker_id=worker_id,
                requested_by=requested_by,
                claim_blank=claim_blank,
                wait_timeout_seconds=wait_timeout_seconds,
            )
        else:
            result = _ensure_desired_seats(
                tid=tid, domain=domain, requested_by=requested_by,
                claim_blank=claim_blank, wait_timeout_seconds=wait_timeout_seconds,
            )
    # The woken seat registered its own rows; the caller's retry routes from the tenant's roster.
    publish_now("ensure_tenant_seat", tenant_id=tid)
    return result


class ReleaseProgress:
    """How far a tenant release's worker seats have got, for releasing its MCP server seats beside them.

    A leaving worker seat is done when its stop or hibernate returned, or
    once its roster row is gone: a hibernating guest retires its own row
    after its drain, so by then it has no command left that could call an
    MCP server. ``state`` is ``go`` when every leaving seat is done, ``kept``
    when one failed (it may still call one), ``wait`` otherwise.
    """

    def __init__(self) -> None:
        self._lock = WorkerLock()
        self.leaving: Optional[List[str]] = None
        self.done: Set[str] = set()
        self.failed: Dict[str, str] = {}
        self.finished = False

    def begin(self, leaving: List[str]) -> None:
        with self._lock:
            self.leaving = list(leaving)

    def mark(self, seat_id: str, error: str = "") -> None:
        with self._lock:
            if error:
                self.failed[seat_id] = error
            else:
                self.done.add(seat_id)

    def finish(self) -> None:
        with self._lock:
            self.finished = True
            if self.leaving is None:
                # The release ended before it knew its seats (it raised): keep the MCP server seats.
                self.failed["*"] = "the worker release did not start"

    def state(self, row_exists: Optional[Callable[[str], bool]] = None) -> str:
        with self._lock:
            if self.failed:
                return "kept"
            if self.leaving is None:
                return "wait"
            pending = [s for s in self.leaving if s not in self.done]
            finished = self.finished
        if not pending:
            return "go"
        if finished:
            return "kept"  # finished with a seat neither done nor failed: be safe
        exists = row_exists or _roster_row_exists
        return "go" if not any(exists(s) for s in pending) else "wait"


def _roster_row_exists(worker_id: str) -> bool:
    from motet.core.distributed.worker_readiness import get_readiness_service

    try:
        return get_readiness_service().get_worker_info(worker_id) is not None
    except Exception as exc:
        logger.warning("release_progress_row_read_failed", seat_id=worker_id, error=str(exc))
        return True


def release_tenant_seats(
    *, tenant_id: str, keep: int = 0, keep_memory: bool = True, progress: Optional[ReleaseProgress] = None,
    seat_id: str = "",
) -> Dict[str, Any]:
    """Scale a tenant down to ``keep`` worker seats.

    On Firecracker, seats are interchangeable and share one snapshot: going
    to zero hibernates one seat (refreshing ``tenant-{id}``) and discards
    the rest, at once; going to ``keep`` > 0 only discards the extras,
    since the seats that stay keep the tenant warm. On a backend that
    cannot hibernate (Docker), every leaving seat is discarded: a worker
    keeps no volume, and its container's lease dies with the release, so
    the next ensure mints a seat. ``progress`` learns the leaving
    seats and each one's outcome as it lands. Provides the operation; the
    idle policy (``tenant_idle``) and operators decide when to call it.

    Going to zero also terminates ``unlisted_tenant_seats``, on either
    substrate: a seat whose roster row lost its claim has no row to trust,
    so it is never the one hibernated as the tenant's snapshot. They are
    listed under ``unlisted`` (and ``discarded`` once gone).

    Compose workers routed to the tenant are not seats
    (``static_tenant_workers``): they stay up and in routing, are listed
    under ``static``, and keep the tenant's MCP server seats up (``progress``
    reports them as staying). A leaving seat whose stop failed and that the host still runs
    goes back to ready (``returned``), so a failed release never leaves a
    live worker out of routing.

    ``seat_id`` releases that one worker seat and keeps the others, as
    ``keep`` would with it chosen to leave: the tenant's last worker seat
    hibernates on a backend that can (its quiesce finishes its commands),
    any other leaves the way a scale-down's do (discarded), and a seat the
    roster does not list is discarded.
    ``SeatReleaseRefused`` when the seat is not one of the tenant's
    running worker seats, is a Compose worker, or would be stopped while
    it runs a command (a stop does not wait for its commands).
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.worker_readiness import get_readiness_service

    progress = progress or ReleaseProgress()
    tid = normalize_tenant_id(tenant_id)
    lifecycle = get_lifecycle_service()
    backend = lifecycle._backend
    try:
        running = _running_seat_ids()
        rows = get_readiness_service().get_tenant_workers(tid)
        static = static_tenant_workers(rows, tid, running=running)
        if static:
            logger.info(
                "tenant_seat_release_static_workers", tenant_id=tid, worker_ids=static,
                note="Compose workers are not seats: they stay up and in routing",
            )
        seats = [wid for wid in tenant_ready_seats(tid) if wid not in static]
        keep = max(0, int(keep))
        if seat_id:
            seats, keep, unlisted = _one_leaving_seat(tid, seat_id, seats, static, rows, running, backend)
            leaving = seats[keep:]
        else:
            leaving = seats[keep:]
            unlisted = unlisted_tenant_seats(tid, seats, running=running) if keep == 0 else []
        if unlisted:
            logger.warning(
                "tenant_seat_release_unlisted_seats", tenant_id=tid, seat_ids=unlisted,
                note="the seat registry records them running for this tenant and the host runs them, "
                     "but the roster does not list them: discarded, not hibernated",
            )
        progress.begin(leaving + unlisted)
        for wid in static:
            # It may still call an MCP server: the tenant's MCP server seats stay up beside it.
            progress.mark(wid, "a Compose worker serves the tenant and stays up")
        try:
            result = _release_leaving(
                tid, lifecycle, backend, seats[:keep], list(leaving), list(unlisted), keep_memory=keep_memory, keep=keep,
                progress=progress,
            )
            result["static"] = static
            result["returned"] = _back_to_routing(tid, [wid for wid in leaving if wid in (result.get("errors") or {})])
        finally:
            # A hibernating guest retires its own row, which does not signal the publisher.
            if leaving or unlisted:
                publish_now("release_tenant_seats", tenant_id=tid)
    finally:
        progress.finish()
    stranded = {wid: n for wid in leaving + unlisted if (n := unread_commands(wid))}
    if stranded:
        # Commands that reached a leaving seat's stream while it left. A woken
        # tenant seat has a new id, so nothing reads them and their callers time out.
        logger.error("tenant_seat_release_stranded_commands", tenant_id=tid, unread=stranded)
        result["stranded"] = stranded
    return result


def _one_leaving_seat(
    tid: str, seat_id: str, seats: List[str], static: List[str], rows: Dict[str, Any], running: Any, backend: Any,
) -> Tuple[List[str], int, List[str]]:
    """``release_tenant_seats(seat_id=...)``'s plan: the seats in order (``seat_id`` last), how many stay, the unlisted to stop.

    Refuses (``SeatReleaseRefused``) a seat that is not the tenant's, a
    Compose worker, and one that would be discarded with commands in
    flight: only a hibernate (the tenant's last seat, on a backend that
    can) waits for them.
    """
    if seat_id in static:
        raise SeatReleaseRefused(f"{seat_id} is a Compose worker serving {tid}, not a seat")
    if seat_id in seats:
        others = [wid for wid in seats if wid != seat_id]
        hibernates = not others and _can_hibernate(backend, seat_id)
        busy = max(0, int(getattr(rows.get(seat_id), "active_commands", 0) or 0))
        if busy and not hibernates:
            raise SeatReleaseRefused(
                f"busy: {busy} command(s) in flight on {seat_id}; it would be discarded, which does not wait for them"
            )
        return others + [seat_id], len(others), []
    if seat_id in unlisted_tenant_seats(tid, seats, running=running):
        busy = max(0, int(getattr(rows.get(seat_id), "active_commands", 0) or 0))
        if busy:
            raise SeatReleaseRefused(f"busy: {busy} command(s) in flight on {seat_id}; its release would cut them")
        return list(seats), len(seats), [seat_id]
    raise SeatReleaseRefused(f"{seat_id} is not one of {tid}'s running worker seats")


def _leave_routing(tenant_id: str, seat_ids: List[str], reason: str) -> None:
    """Mark ``tenant_id``'s leaving seats ``terminating`` and publish its roster, before they stop.

    Routing skips them from the next route on, while they keep reading
    their streams until the stop; their heartbeats keep the state. A removed
    row would instead be re-registered by the seat's next heartbeat.
    """
    if not seat_ids:
        return
    from motet.core.distributed.worker_readiness import WorkerState, get_readiness_service

    readiness = get_readiness_service()
    for seat_id in seat_ids:
        try:
            readiness.update_worker_state(seat_id, WorkerState.TERMINATING)
        except Exception as exc:
            logger.warning("seat_leave_routing_failed", seat_id=seat_id, error=str(exc))
    publish_now(reason, tenant_id=tenant_id)


def _back_to_routing(tenant_id: str, failed: List[str]) -> List[str]:
    """``tenant_id``'s leaving seats whose stop failed and that the host still runs, put back to ready.

    A seat that drained has already retired its own row and is not
    re-created; a host that cannot say what it runs leaves them as they are.
    """
    if not failed:
        return []
    from motet.core.distributed.worker_readiness import WorkerState, get_readiness_service

    running = _running_seat_ids()
    if running is None:
        logger.warning(
            "tenant_seat_release_failed_seats_left", seat_ids=failed,
            note="the host cannot say what it runs; left terminating",
        )
        return []
    readiness = get_readiness_service()
    rows = readiness.get_tenant_workers(tenant_id)
    back: List[str] = []
    for seat_id in failed:
        if seat_id not in running or seat_id not in rows:
            continue
        try:
            readiness.update_worker_state(seat_id, WorkerState.READY)
            back.append(seat_id)
        except Exception as exc:
            logger.error("tenant_seat_back_to_routing_failed", seat_id=seat_id, error=str(exc), exc_info=True)
    if back:
        logger.warning("tenant_seat_release_failed_back_to_routing", seat_ids=back)
    return back


def _retire_row(readiness: Any, seat_id: str) -> None:
    try:
        readiness.remove_worker(seat_id)
    except Exception as exc:
        logger.warning("seat_row_retire_failed", seat_id=seat_id, error=str(exc))


def _release_leaving(
    tid: str, lifecycle: Any, backend: Any, kept: List[str], leaving: List[str], unlisted: List[str], *,
    keep_memory: bool, keep: int, progress: ReleaseProgress,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "tenant_id": tid, "kept": kept, "hibernated": None, "discarded": [], "errors": {},
        "unlisted": list(unlisted), "outcomes": {},
    }
    # Out of routing first, still reading its stream until it stops: a command
    # routed before the publish lands where it is still read. An unlisted
    # seat's row (if any) goes too, so it is not taken for a blank to claim.
    _leave_routing(tid, leaving + unlisted, "release_tenant_seats")
    # One leaving seat keeps the tenant's version when this is a release to zero
    # and its host can hibernate; every other one is discarded (nothing to keep).
    chosen = None
    if keep_memory and keep == 0 and leaving and _can_hibernate(backend, leaving[0]):
        chosen = leaving.pop(0)
    readiness = None if _hibernates(backend) else _readiness()

    def _leave(worker_id: str) -> Dict[str, Any]:
        started = time.monotonic()
        try:
            if worker_id == chosen:
                answer = release_on_backend(backend, worker_id, tid)
            else:  # a worker has no volume: its stop is a discard
                answer = lifecycle.stop_worker(worker_id)
        except Exception as exc:  # counted as this seat's error; the others still leave
            logger.warning("release_tenant_seat_leave_failed", tenant_id=tid, worker_id=worker_id,
                           error_type=type(exc).__name__, error=str(exc), exc_info=True)
            answer = {"success": False, "error": f"{type(exc).__name__}: {exc}"}
        answer = {**answer, "seconds": round(time.monotonic() - started, 2)}
        error = "" if answer.get("success") else str(
            answer.get("error") or answer.get("note") or ("hibernate failed" if worker_id == chosen else "stop failed")
        )
        if not error and readiness is not None:
            # A hibernating guest retires its own roster row at quiesce; a
            # removed container cannot, so the control plane removes it.
            _retire_row(readiness, worker_id)
        progress.mark(worker_id, error)
        return answer

    # The hibernate and the discards together: a discard needs no quiesce and
    # no memory-file write, so it does not wait behind the hibernate.
    order = ([chosen] if chosen else []) + leaving + unlisted
    answers = portal_run_many(_leave, [(w,) for w in order])
    result["seconds"] = {}
    for worker_id, answer in zip(order, answers):
        if isinstance(answer, BaseException):
            answer = {"success": False, "error": f"{type(answer).__name__}: {answer}"}
        result["seconds"][worker_id] = answer.get("seconds")
        if not answer.get("success"):
            result["errors"][worker_id] = str(answer.get("error") or answer.get("note") or "release failed")
            continue
        outcome = answer_outcome(answer, worker_id)
        result["outcomes"][worker_id] = outcome
        if outcome == OUTCOME_HIBERNATED:
            result["hibernated"] = worker_id
            result["snapshot_id"] = answer.get("snapshot_id")
            if answer.get("timings"):
                result["hibernate_timings"] = answer.get("timings")
        else:
            result["discarded"].append(worker_id)
    logger.info(
        "release_tenant_seats", tenant_id=tid, kept=len(result["kept"]), hibernated=result["hibernated"],
        discarded=len(result["discarded"]), errors=len(result["errors"]), seconds=result["seconds"],
    )
    return result


def _readiness() -> Any:
    from motet.core.distributed.worker_readiness import get_readiness_service

    return get_readiness_service()


# A tenant's CPU share, by its domain record's ``tier``. cgroup v2
# ``cpu.weight`` is proportional and only bites under contention: a seat at
# 50 gets half the CPU of one at 100 *while they compete*, and an idle host
# runs everything at full speed. Tier is a free-form string on the record,
# so the map is configuration, not an invented plan ladder.
_DEFAULT_TIER_CPU_WEIGHTS = {"standard": 100}
_FALLBACK_CPU_WEIGHT = 100


def tier_cpu_weight(tier: Optional[str]) -> int:
    """``cpu.weight`` for a tenant's seats, from MOTET_FC_TIER_CPU_WEIGHTS (``tier=weight,…``)."""
    weights = dict(_DEFAULT_TIER_CPU_WEIGHTS)
    for pair in (os.environ.get("MOTET_FC_TIER_CPU_WEIGHTS") or "").split(","):
        name, _, raw = pair.partition("=")
        if name.strip() and raw.strip().isdigit():
            weights[name.strip().lower()] = int(raw)
    return weights.get((tier or "").strip().lower(), _FALLBACK_CPU_WEIGHT)


def max_seats_per_tenant() -> int:
    """Platform cap on a tenant's worker seats, whatever its record says (default 4)."""
    return max(1, env_int("MOTET_FC_MAX_SEATS_PER_TENANT", 4))


def unlisted_tenant_seats(tenant_id: str, listed: Iterable[str], *, running: Any = _UNSET) -> List[str]:
    """The tenant's worker seats the roster does not list: the seat registry records them running for it, the host runs them.

    A seat whose roster row lost its claim (a write put ``unassigned`` back
    over it) is still the tenant's and still running, but routing and
    ``tenant_ready_seats`` cannot see it. ``listed`` is the seats the caller
    already has from the roster. Empty when the host cannot say what it runs
    (``running`` None): a record alone may be stale.
    """
    from motet.core.distributed.seats.registry import STATE_RUNNING, get_seat_registry

    try:
        # Every host's: a fleet routes each stop to the seat's own host.
        records = get_seat_registry().list(tenant_id=tenant_id, role=WORKER_ROLE, state=STATE_RUNNING)
    except Exception as exc:
        logger.warning("tenant_unlisted_seats_lookup_failed", tenant_id=tenant_id, error=str(exc))
        return []
    known = set(listed)
    candidates = sorted(r.seat_id for r in records if r.seat_id not in known)
    if not candidates:
        return []
    if running is _UNSET:
        running = _running_seat_ids()
    if running is None:
        logger.warning(
            "tenant_unlisted_seats_unconfirmed", tenant_id=tenant_id, seat_ids=candidates,
            note="the host cannot say what it runs; left as they are",
        )
        return []
    return [seat_id for seat_id in candidates if seat_id in running]


def tenant_ready_seats(tenant_id: str) -> List[str]:
    """Worker ids seated for ``tenant_id`` that routing can use now: ready on the roster, and not ghosts.

    The roster says what takes work and cleans itself up; the tenant is the
    seat registry's where it has a record (a seat's own roster row is its
    claim, not a fact).
    """
    from motet.core.distributed.worker_readiness import get_readiness_service

    ready: List[str] = []
    workers = get_readiness_service().get_tenant_workers(tenant_id)
    trusted = _trusted_assignments(workers)
    for wid, info in workers.items():
        if trusted.get(wid) != tenant_id or _state_value(info) not in _READY_STATES:
            continue
        if _is_ghost_seat(info) or _is_side_seat(info):
            continue
        ready.append(str(info.worker_id))
    return sorted(ready)


def _ensure_desired_seats(
    *,
    tid: str,
    domain: Any,
    requested_by: Optional[str],
    claim_blank: Optional[ClaimBlank],
    wait_timeout_seconds: float,
) -> Dict[str, Any]:
    """Bring the tenant to its record's ``desired_workers`` (seat-roles note §3.8, lever 3), all seats at once.

    The first seat goes through the one-seat path with no id, so it finds
    a seat the tenant already has; every additional seat goes through the
    same path with a freshly minted id (an unknown id is never "already
    seated"): on Firecracker a clone of the tenant's snapshot when there
    is one, else a blank woken for the tenant and claimed. The ids are
    minted before anything starts and the ensures run together under the
    tenant lock, so a two-worker tenant's wake costs one seat's start, not
    two in a row (dev-ec2: 2.85 s to 1.8 s). Seats are interchangeable —
    one snapshot per tenant, no seat index. A failure on an additional
    seat is reported and does not fail the ensure: the tenant has a seat.
    """
    from motet.core.workers.sync_portal import portal_run_many

    def _first() -> Dict[str, Any]:
        try:
            return _ensure_tenant_seat_locked(
                tid=tid, domain=domain, worker_id=None,
                requested_by=requested_by, claim_blank=claim_blank, wait_timeout_seconds=wait_timeout_seconds,
            )
        except Exception as exc:  # a claim fails as CommandExecutionError, a start as RuntimeError
            if not _seat_crashed(exc):
                raise
            # The guest died under the wake (a KVM entry failure on a busy
            # nested-virtualization host); a fresh seat almost always comes up.
            logger.warning("ensure_tenant_seat_retry_after_seat_crash", tenant_id=tid, error=str(exc)[:300])
            return _ensure_tenant_seat_locked(
                tid=tid, domain=domain, worker_id=None,
                requested_by=requested_by, claim_blank=claim_blank, wait_timeout_seconds=wait_timeout_seconds,
            )

    def _additional(seat_id: str) -> Dict[str, Any]:
        return _ensure_tenant_seat_locked(
            tid=tid, domain=domain, worker_id=seat_id,
            requested_by=requested_by, claim_blank=claim_blank, wait_timeout_seconds=wait_timeout_seconds,
        )

    desired = max(1, int(getattr(domain, "desired_workers", 1) or 1))
    wanted = min(desired, max_seats_per_tenant())
    have = set(tenant_ready_seats(tid))
    have.discard("")
    # The first ensure lands on one of ``have`` when there is one, else on a
    # new seat: either way the tenant has max(len(have), 1) after it.
    extra_ids: List[str] = []
    while max(len(have), 1) + len(extra_ids) < wanted:
        extra_ids.append(mint_tenant_seat_id(have | set(extra_ids)))

    def _run(fn: Any, *args: Any) -> Dict[str, Any]:
        answer: Dict[str, Any] = fn(*args)
        return answer

    outcomes = portal_run_many(_run, [(_first,)] + [(_additional, seat_id) for seat_id in extra_ids])
    first = outcomes[0]
    if isinstance(first, BaseException):
        raise first
    result = dict(first)
    seats = [{"worker_id": first.get("worker_id"), "path": first.get("path")}]
    have.add(str(first.get("worker_id") or ""))
    have.discard("")
    for seat_id, extra in zip(extra_ids, outcomes[1:]):
        if isinstance(extra, BaseException):
            logger.error("ensure_tenant_seat_additional_failed", tenant_id=tid, worker_id=seat_id, error=str(extra))
            result["additional_seat_error"] = str(extra)
            continue
        have.add(str(extra.get("worker_id") or seat_id))
        seats.append({"worker_id": extra.get("worker_id"), "path": extra.get("path")})
    result.update({"desired_workers": desired, "seats_wanted": wanted, "seat_count": len(have), "seats": seats})
    if desired > wanted:
        result["seats_capped_by"] = "MOTET_FC_MAX_SEATS_PER_TENANT"
    return result


def _ensure_tenant_seat_locked(
    *,
    tid: str,
    domain: Any,
    worker_id: Optional[str],
    requested_by: Optional[str],
    claim_blank: Optional[ClaimBlank],
    wait_timeout_seconds: float,
) -> Dict[str, Any]:
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    existing = _find_existing_seat(tid, worker_id)
    if existing is not None and _is_ghost_seat(existing):
        # The roster says seated, the host says that seat is not running
        # (an agent restart kills its VMs and the guests never retire their
        # rows). Trusting the row would answer "already seated" forever.
        from motet.core.distributed.worker_readiness import get_readiness_service

        logger.warning(
            "ensure_tenant_seat_ghost_row_removed",
            tenant_id=tid,
            worker_id=existing.worker_id,
        )
        get_readiness_service().remove_worker(existing.worker_id)
        existing = None
    if existing is not None:
        logger.info(
            "ensure_tenant_seat_already_seated",
            tenant_id=tid,
            worker_id=existing.worker_id,
            requested_by=requested_by,
        )
        return {
            "tenant_id": tid,
            "worker_id": existing.worker_id,
            "path": "already_seated",
            "claimed": False,
        }

    lifecycle = get_lifecycle_service()
    backend = lifecycle._backend

    # Lease mode (vault note §6a, D5): an already-running blank woke for
    # nobody and holds no lease, so it cannot read a tenant KEK. Always
    # wake one for the tenant instead — a restore is ~0.1 s, so a
    # pre-warmed pool buys nothing, and there is one delivery path.
    lease_mode = backend.vault_mode() == "lease"
    blank_id = None if lease_mode else _find_blank_to_claim(worker_id)
    if blank_id:
        _wait_for_ready(blank_id, timeout_seconds=wait_timeout_seconds)
        if claim_blank is None:
            raise RuntimeError(
                "claim_blank callback is required to claim a blank worker"
            )
        # Routing trusts the registry's tenant, not the roster the claim
        # makes the worker write; record it first.
        from motet.core.distributed.seats.registry import get_seat_registry

        get_seat_registry().set_tenant(blank_id, tid)
        claim_result: Optional[Dict[str, Any]] = claim_blank(blank_id, tid)
        _wait_for_assignment(blank_id, tid, timeout_seconds=wait_timeout_seconds)
        _retire_blank_stream(blank_id, tid)
        hibernate_result = _maybe_hibernate_after_claim(
            backend, worker_id=blank_id, tenant_id=tid
        )
        path = (
            "claim_and_hibernate"
            if hibernate_result is not None
            else "claim_running_blank"
        )
        logger.info(
            "ensure_tenant_seat_claimed_running_blank",
            tenant_id=tid,
            worker_id=blank_id,
            path=path,
            requested_by=requested_by,
        )
        out: Dict[str, Any] = {
            "tenant_id": tid,
            "worker_id": blank_id,
            "path": path,
            "backend": "firecracker",
            "claimed": True,
            "claim": claim_result,
        }
        if hibernate_result is not None:
            out["hibernate"] = hibernate_result
            out["snapshot_id"] = hibernate_result.get("snapshot_id")
            out["shelf"] = "tenant"
        return out

    # A released worker is discarded or hibernated; a tenant snapshot restores under any id.
    seat_id = (worker_id or "").strip() or mint_tenant_seat_id()

    # A backend that hibernates keeps the tenant's warm version and a blank pool
    # to wake when there is none; one that does not (Docker) runs a fresh
    # container, which comes up already assigned. Absence of a shelf is not
    # "no warm seat", it is "no warm/cold distinction at all", and those take
    # different paths below.
    has_shelf = _hibernates(backend)
    snapshot_id = backend.tenant_snapshot_id(tid) if has_shelf else None
    worker_result: Dict[str, Any]

    # The seat's task slots are the tenant's (ADR-0151 slots_per_worker), sent
    # with the wake; the golden's identity holds one default for everyone. The
    # tenant's CPU share goes with it; the host knows weights, not plans.
    start_options: Dict[str, Any] = {"cpu_weight": tier_cpu_weight(getattr(domain, "tier", ""))}
    slots = int(getattr(domain, "slots_per_worker", 0) or 0)
    if slots > 0:
        start_options["concurrency"] = slots

    def _start_blank(by_load: bool = False) -> Dict[str, Any]:
        # Who the blank is woken for: recorded in the seat registry, not sent to the host.
        options: Dict[str, Any] = {**start_options, "tenant_id": tid}
        if by_load and Capability.PLACE_BY_LOAD in backend.capabilities:
            options["by_load"] = True
        gate_tenant_records(tid)
        return lifecycle.start_worker(seat_id, **options)

    def _start_tenant() -> Dict[str, Any]:
        return start_gated(backend, SeatStart(role=WORKER_ROLE, seat_id=seat_id, tenant_id=tid, **start_options))

    def _start_worker() -> Dict[str, Any]:
        if not has_shelf:
            # Nothing to restore from and no blank pool to wake: mint the seat
            # directly. It comes up already assigned, so the result carries
            # shelf="tenant" and no claim follows.
            return _start_tenant()
        if not snapshot_id:
            return _start_blank()
        result = _start_tenant()
        if result.get("success"):
            return result
        if result.get("note") == "no_capacity":
            # Every host that can restore the tenant's version is full. Wake a
            # blank where there is room and claim it: slower, and the warm state
            # stays behind in the version, but the tenant is served. The version
            # is kept; the next release writes a newer one where the seat ran.
            # dev-ec2, 2026-10-05: a burst failed a tenant whose version sat on
            # a full host that had not pushed it to the bucket yet.
            logger.warning(
                "ensure_tenant_seat_version_host_full",
                tenant_id=tid, worker_id=seat_id, snapshot_id=snapshot_id, error=str(result.get("error"))[:200],
            )
            return _start_blank(by_load=True)
        # The tenant's warm snapshot is gone (a rebuilt host, an operator, a
        # sweep) but its handle is still recorded. A tenant must not be
        # unseatable because of that: fall back to a blank and claim it, which
        # is what a tenant that never hibernated does. dev-ec2 wedged here.
        if not _snapshot_missing(result.get("error")):
            return result
        logger.warning(
            "ensure_tenant_seat_tenant_snapshot_missing",
            tenant_id=tid, worker_id=seat_id, snapshot_id=snapshot_id, error=str(result.get("error")),
        )
        _forget_tenant_snapshot(backend, tid)
        return _start_blank()

    # The start blocks on the host agent until a guest marker shows (up to its listen-ready
    # timeout). Where an ensure's seconds go, in its answer and its completion log.
    timings: Dict[str, float] = {}
    t_step = time.monotonic()
    worker_result = _start_worker()
    timings["start_s"] = round(time.monotonic() - t_step, 3)

    if not worker_result.get("success"):
        raise RuntimeError(
            worker_result.get("error") or f"Failed to start seat {seat_id}"
        )

    try:
        t_step = time.monotonic()
        _stamp(seat_id, worker_result)
        timings["stamp_s"] = round(time.monotonic() - t_step, 3)

        claimed = False
        claim_result = None
        hibernate_result = None
        # What actually started, not what the shelf handle said before it: a
        # tenant restore whose snapshot turned out to be gone falls back to a
        # blank above, and that seat still has to be claimed.
        restored_tenant_snapshot = worker_result.get("shelf") == "tenant"
        if restored_tenant_snapshot:
            t_step = time.monotonic()
            _wait_for_assignment(seat_id, tid, timeout_seconds=wait_timeout_seconds)
            timings["wait_assigned_s"] = round(time.monotonic() - t_step, 3)
            # Both arrive already assigned, but by different means: a shelf-keeping
            # backend restored a snapshot, a shelf-less one minted the seat with
            # the assignment in its environment. Reporting "restore" for a mint
            # would be a small lie in a field operators read.
            path = "restore_tenant" if has_shelf else "mint_tenant"
        else:
            t_step = time.monotonic()
            _wait_for_assignment(
                seat_id, "unassigned", timeout_seconds=wait_timeout_seconds
            )
            timings["wait_unassigned_s"] = round(time.monotonic() - t_step, 3)
            t_step = time.monotonic()
            _wait_for_ready(seat_id, timeout_seconds=wait_timeout_seconds)
            timings["wait_ready_s"] = round(time.monotonic() - t_step, 3)
            if claim_blank is None:
                raise RuntimeError("claim_blank callback is required after a blank restore")
            t_step = time.monotonic()
            claim_result = claim_blank(seat_id, tid)
            timings["claim_s"] = round(time.monotonic() - t_step, 3)
            claimed = True
            t_step = time.monotonic()
            _wait_for_assignment(seat_id, tid, timeout_seconds=wait_timeout_seconds)
            timings["wait_assigned_s"] = round(time.monotonic() - t_step, 3)
            _retire_blank_stream(seat_id, tid)
            hibernate_result = _maybe_hibernate_after_claim(
                backend, worker_id=seat_id, tenant_id=tid
            )
            path = (
                "claim_and_hibernate"
                if hibernate_result is not None
                else "restore_blank_and_claim"
            )
    except BaseException as exc:
        # The seat started but the ensure failed after it (no assignment, a
        # claim that failed): stop it, or it runs for the tenant with nothing
        # routed to it and the next ensure starts another. A seat that was
        # already running before this ensure is not this ensure's to stop.
        if worker_result.get("note") != "already_running":
            _stop_failed_start(backend, seat_id, tid, exc)
        raise

    logger.info(
        "ensure_tenant_seat_completed",
        tenant_id=tid,
        worker_id=seat_id,
        path=path,
        snapshot_id=snapshot_id,
        requested_by=requested_by,
        timings=timings,
    )
    result: Dict[str, Any] = {
        "tenant_id": tid,
        "worker_id": seat_id,
        "path": path,
        "backend": _backend_name(backend),
        "shelf": worker_result.get("shelf"),
        "snapshot_id": worker_result.get("snapshot_id") or (snapshot_id if restored_tenant_snapshot else ""),
        "slot": worker_result.get("slot"),
        "claimed": claimed,
        "claim": claim_result,
        "start": worker_result,
        "timings": timings,
    }
    if path == "claim_and_hibernate" and hibernate_result is not None:
        result["hibernate"] = hibernate_result
        result["snapshot_id"] = hibernate_result.get("snapshot_id") or result.get(
            "snapshot_id"
        )
        result["shelf"] = "tenant"
    return result


def _discard_released_seat_of_another_class(backend: Any, seat_id: str, tenant_id: str, size_class: str) -> None:
    """Discard a released seat whose kept memory or volume is of another size class than its next start asks.

    An organization that changes a package's class (``seat_settings``)
    gets a cold start on the new class, as a new pin re-mints a bundle
    seat: a hibernated seat would restore its old class. A running seat is
    left to its release; a record with no class, or a start that names
    none, is left alone. Never raises: a discard that fails leaves the
    start to restore the old class.
    """
    from motet.core.distributed.seats.registry import get_seat_registry, is_released

    if not size_class:
        return
    try:
        record = get_seat_registry().get(seat_id)
        if record is None or not is_released(record.state) or not record.size_class or record.size_class == size_class:
            return
        answer = backend.discard_seat(seat_id)
        logger.info("seat_discarded_for_new_class", seat_id=seat_id, tenant_id=tenant_id, was=record.size_class,
                    size_class=size_class, success=bool(answer.get("success")))
    except Exception as exc:
        logger.warning("seat_discard_for_new_class_failed", seat_id=seat_id, tenant_id=tenant_id, size_class=size_class,
                       error=str(exc), error_type=type(exc).__name__)


def discard_worker_seat(seat_id: str) -> Dict[str, Any]:
    """Stop a seat for good: the backend stops it, then its roster row and its record go. The backend's answer."""
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.worker_readiness import get_readiness_service

    answer = get_lifecycle_service().stop_worker(seat_id)
    if answer.get("success"):
        _retire_row(get_readiness_service(), seat_id)
        get_seat_registry().record_discard(seat_id)
    return answer


def _stop_failed_start(backend: Any, seat_id: str, tid: str, error: BaseException) -> None:
    """Stop a seat whose ensure failed after it started, its row and record with it. Never raises."""
    logger.error("ensure_tenant_seat_failed_after_start", tenant_id=tid, worker_id=seat_id, error=str(error),
                 error_type=type(error).__name__)
    try:
        answer = discard_worker_seat(seat_id)
        if not answer.get("success"):
            logger.error("ensure_tenant_seat_failed_start_not_stopped", tenant_id=tid, worker_id=seat_id,
                         error=str(answer.get("error") or "stop failed"))
    except Exception as exc:
        logger.error("ensure_tenant_seat_failed_start_not_stopped", tenant_id=tid, worker_id=seat_id, error=str(exc),
                     exc_info=True)


# --- MCP server and workspace seats ---# --- MCP server seats (seat-roles note §3.6, spike) ---


def workspace_names(
    *, tenant_id: str, conversation_id: str, bundle_id: str, skill_name: str, call_id: str = "",
    workspace_id: str = "",
) -> Dict[str, str]:
    """The three names a workspace derives from its key, and nothing else (seat-roles note §3.13).

    The key is (tenant, conversation, bundle, skill): the conversation
    workspace has no bundle or skill, a skill workspace names both. The
    image stack is not part of it, since each kind runs on one stack (the
    `code` stack, or the skill's bundle stack). ``workspace_key`` is one
    string for the key; ``seat_id`` is a seat id the router and registry
    accept; ``volume_id`` names the disk that follows the workspace and
    carries the tenant so a host operator can read the shelf. A fresh
    workspace (``call_id``) puts ``call:<call_id>`` in the conversation
    slot, and a person's own workspace (``workspace_id``) puts
    ``own:<workspace_id>`` there; a conversation id may take neither
    prefix, so none of them collide.
    """
    tid = normalize_tenant_id(tenant_id)
    for prefix in (FRESH_WORKSPACE_SLOT_PREFIX, OWN_WORKSPACE_SLOT_PREFIX):
        if (conversation_id or "").startswith(prefix):
            raise ValueError(f"conversation id {conversation_id!r} takes the workspace prefix {prefix!r}")
    if workspace_id:
        slot = f"{OWN_WORKSPACE_SLOT_PREFIX}{workspace_id}"
    else:
        slot = f"{FRESH_WORKSPACE_SLOT_PREFIX}{call_id}" if call_id else (conversation_id or "")
    tuple_text = "\x1f".join((tid, slot, bundle_id or "", skill_name or ""))
    key = hashlib.sha256(tuple_text.encode("utf-8")).hexdigest()[:12]
    return {"workspace_key": key, "seat_id": f"workspace_{key}", "volume_id": f"ws-{tid}-{key}"}


def _require_owner_in_tenant(owner_seat_id: str, tenant_id: str) -> None:
    """A workspace is ensured for its owner's tenant only.

    The owner is the worker seat dispatching into the workspace. When the
    registry or the roster says that seat belongs to another tenant, the
    request names a tenant it does not serve and is refused (the link it
    would return carries the workspace's secret). An owner with no record
    whose roster row names no assignment serves no tenant and is refused
    too.
    """
    owner = (owner_seat_id or "").strip()
    tid = normalize_tenant_id(tenant_id)
    if not owner or not tid:
        return
    other: Optional[str] = None
    recorded = False
    try:
        from motet.core.distributed.seats.registry import get_seat_registry

        record = get_seat_registry().get(owner)
        if record is not None and record.tenant_id:
            recorded = record.tenant_id.lower() == tid
            if not recorded:
                other = record.tenant_id
    except Exception as exc:
        logger.warning("workspace_owner_record_unreadable", owner=owner, error=str(exc))
    if other is None:
        try:
            from motet.core.distributed.worker_readiness import get_readiness_service

            info = get_readiness_service().get_worker_info(owner)
        except Exception as exc:
            logger.warning("workspace_owner_assignment_unreadable", owner=owner, error=str(exc))
        else:
            assigned = _assignment_of(info)
            if assigned and assigned.lower() != tid:
                other = assigned
            elif info is not None and not assigned and not recorded:
                raise PermissionError(f"worker {owner!r} serves no tenant; it cannot own {tid!r}'s workspace")
    if other is not None:
        raise PermissionError(f"worker {owner!r} serves tenant {other!r}, not {tid!r}; it cannot own {tid!r}'s workspace")


def ensure_workspace_seat(
    *, tenant_id: str, conversation_id: str, bundle_id: str, skill_name: str, image_stack: str,
    owner_seat_id: str, oci_image_ref: str = "", call_id: str = "", network: Optional[Dict[str, Any]] = None,
    workspace_id: str = "",
) -> Dict[str, Any]:
    """Wake the workspace seat for one workspace tuple and return where its owner connects.

    The shape of ``ensure_mcp_server_seat``: the owner is the worker seat
    dispatching into the workspace, and the host restores the image
    stack's golden with the workspace's volume. ``call_id`` makes a fresh
    workspace for that one call: keyed on the call, marked fresh on its
    record, and discarded after it (``discard_workspace_seat``).
    ``workspace_id`` is a person's own workspace: keyed on it, in no
    conversation, at its record's size, and refused once its record is
    gone. ``network`` is a skill workspace's policy: a Docker backend makes a
    limited one with no network of its own behind its gate; a Firecracker
    host holds each request to it instead and ignores it here.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    backend = get_lifecycle_service()._backend
    _require_owner_in_tenant(owner_seat_id, tenant_id)
    if workspace_id and (conversation_id or bundle_id or skill_name or call_id):
        raise ValueError("a person's own workspace is named by its id alone")
    names = workspace_names(
        tenant_id=tenant_id, conversation_id=conversation_id, bundle_id=bundle_id, skill_name=skill_name,
        call_id=call_id, workspace_id=workspace_id,
    )
    options = {
        "image_stack": image_stack, "volume_id": names["volume_id"], "workspace_key": names["workspace_key"],
        "owner_seat_id": owner_seat_id, "conversation_id": conversation_id, "bundle_id": bundle_id,
        "skill_name": skill_name, "bundle_disk": bundle_disk_name(oci_image_ref),
        "oci_image_ref": oci_image_ref, "call_id": call_id, "network": network, "workspace_id": workspace_id,
        "size_class": _workspace_size_class(tenant_id, bundle_id=bundle_id, skill_name=skill_name,
                                            workspace_id=workspace_id),
    }
    # A stack's own image: its disk is made here when the host lacks it
    # (before the seat lock; a first export takes minutes).
    from motet.core.distributed.seats.stack_disks import ensure_stack_disk

    stack_disk = ensure_stack_disk(backend, oci_image_ref)
    try:
        with _TenantSeatLock(tenant_id, seat_id=names["seat_id"], wait_seconds=_LINKED_SEAT_LOCK_WAIT_S,
                             ttl_seconds=_LINKED_SEAT_LOCK_TTL_S):
            return _ensure_workspace_seat_locked(backend, names, tenant_id=tenant_id, options=options)
    except RuntimeError as exc:
        if stack_disk is not None and not stack_disk.get("success"):
            raise RuntimeError(f"{exc}; the {image_stack} stack disk was not built: {stack_disk.get('error')}") from exc
        raise


def _workspace_size_class(tenant_id: str, *, bundle_id: str, skill_name: str, workspace_id: str = "") -> str:
    """The size class a workspace runs in: a person's own workspace's record's, a skills bundle's as the tenant's
    install approved it; else its kind's."""
    if workspace_id:
        from motet.core.distributed.seats.own_workspaces import get as get_own_workspace

        ws = get_own_workspace(tenant_id, workspace_id)
        return ws.size_class if ws is not None else CONVERSATION_WORKSPACE_CLASS
    if skill_name and bundle_id:
        from motet.core.bundles.exec_approval import installed_size_class
        from motet.core.distributed.redis_manager import get_sync_redis_client

        return installed_size_class(get_sync_redis_client(), tenant_id, bundle_id)
    return SKILL_WORKSPACE_CLASS if skill_name else CONVERSATION_WORKSPACE_CLASS


def _ensure_workspace_seat_locked(
    backend: Any, names: Dict[str, str], *, tenant_id: str, options: Dict[str, Any],
) -> Dict[str, Any]:
    image_stack = options["image_stack"]
    conversation_id = str(options.get("conversation_id") or "")
    if conversation_id:
        from motet.core.distributed.seats.workspace_tombstones import is_conversation_deleted

        # Under the seat's lock: a delete's discard waits for this ensure, or this ensure sees its tombstone.
        if is_conversation_deleted(tenant_id, conversation_id):
            raise ConversationDeleted(f"conversation {conversation_id!r} was deleted; it has no workspace")
    workspace_id = str(options.get("workspace_id") or "")
    if workspace_id:
        from motet.core.distributed.seats.own_workspaces import get as get_own_workspace

        # Under the seat's lock: a delete removes the record before it discards, so this ensure sees it gone.
        if get_own_workspace(tenant_id, workspace_id) is None:
            raise OwnWorkspaceDeleted(f"workspace {workspace_id!r} was deleted")
    if not options.get("call_id"):
        _check_workspace_storage(tenant_id, names["seat_id"])
    from motet.core.distributed.seats.roles import workspace_size
    from motet.core.distributed.seats.seat_budget import budget_claim

    with budget_claim(tenant_id, names["seat_id"], role=WORKSPACE_ROLE, size_class=workspace_size(options).size_class.name,
                      what=str(options.get("skill_name") or "")):
        result = start_gated(backend, SeatStart(role=WORKSPACE_ROLE, seat_id=names["seat_id"], tenant_id=tenant_id,
                                                options=options))
    if not result.get("success"):
        raise RuntimeError(f"workspace seat {names['seat_id']} on {image_stack} did not start: {result.get('error')}")
    if not link_proven(result.get("link")):
        from motet.core.execution.workspace_seat_client import LinkUnproven

        logger.error("workspace_seat_link_unproven", seat_id=names["seat_id"], tenant_id=tenant_id,
                     method=result.get("method"), proof=(result.get("link") or {}).get("proof") or None)
        raise LinkUnproven(f"workspace seat {names['seat_id']} answered a link that names no proof; nothing is sent "
                           "to it")
    snapshot_id = str(result.get("snapshot_id") or "")
    generation = 0
    try:
        from motet.core.distributed.seats.registry import get_seat_registry

        registry = get_seat_registry()
        record = registry.get(names["seat_id"])
        generation = record.generation if record is not None else 0
    except Exception as e:  # the registry only guards; the seat is up
        record = None
        logger.warning("ensure_workspace_seat_generation_unknown", seat_id=names["seat_id"], error=str(e))
    if record is not None:
        try:
            _record_workspace_accounts(registry, record, options)
        except Exception as e:  # the ops list's column only; the seat is up and the call goes on
            logger.warning("ensure_workspace_seat_accounts_not_recorded", seat_id=names["seat_id"], error=str(e),
                           error_type=type(e).__name__)
    return {
        **names,
        "generation": generation,
        "snapshot_id": snapshot_id,
        "bundle": result.get("bundle") or options["bundle_disk"],
        "link": result.get("link"),
        # The host's breakdown of the start, and the start request's own seconds on a Firecracker host.
        "timings": result.get("timings"),
        "wake_seconds": result.get("wake_seconds"),
    }


def link_proven(link: Any) -> bool:
    """Whether a workspace's link names the proof its owner dials (``motet.core.seat.link.LINK_PROOF``) and a secret."""
    from motet.core.seat.link import LINK_PROOF

    return isinstance(link, Mapping) and link.get("proof") == LINK_PROOF and bool(link.get("secret"))


# What a workspace's record holds under ``accounts`` once it was given some and has none now: a seat that is
# already running keeps its record's fields across an ensure, and the registry never writes an empty field.
WORKSPACE_NO_ACCOUNTS = "-"
_ACCOUNT_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


def ensure_accounts(options: Mapping[str, Any]) -> List[str]:
    """The Lockbox entries an ensure says the workspace's code was given, by name: those its network names when
    it runs behind its proxy for a person's credentials (``{"mode": "open", "proxied": True, "entries": [...]}``)."""
    network = options.get("network")
    if not isinstance(network, Mapping) or not network.get("proxied"):
        return []
    named = network.get("entries")
    if not isinstance(named, (list, tuple)):
        return []
    return sorted({str(name) for name in named if isinstance(name, str) and _ACCOUNT_NAME.match(name)})


def _record_workspace_accounts(registry: Any, record: Any, options: Mapping[str, Any]) -> None:
    """Keep on the workspace's record which accounts this ensure gave it (names only), for the ops list.

    Nothing is written for a workspace that has none and whose record
    says so (a start writes the record's fields anew, with none), or when
    the record already names the same ones: an ensure of an ordinary
    workspace costs no write. A seat that kept running keeps its record,
    so one that had some and has none now is marked ``-``.
    """
    wanted = ",".join(ensure_accounts(options))
    held = str((record.fields or {}).get("accounts") or "")
    if wanted == held or (not wanted and held in ("", WORKSPACE_NO_ACCOUNTS)):
        return
    registry.set_fields(record.seat_id, {"accounts": wanted or WORKSPACE_NO_ACCOUNTS})


def record_accounts(fields: Mapping[str, Any]) -> List[str]:
    """The entry names a workspace's record holds under ``accounts``, as ``_record_workspace_accounts`` wrote
    them; none for a record with no field or with the marker for none."""
    held = str((fields or {}).get("accounts") or "")
    return [] if held in ("", WORKSPACE_NO_ACCOUNTS) else [name for name in held.split(",") if name]


def _check_workspace_storage(tenant_id: str, seat_id: str) -> None:
    """Refuse a new kept workspace while the tenant's kept workspaces use its workspace storage; one that exists wakes.

    The use is the sum of the workspaces' last reports
    (``workspace_usage``); the storage is the tenant's plan or its admin's
    lower limit. A workspace already made (running or released) is never
    refused, so a call is never cut off and a person's files stay
    reachable; a fresh workspace (one call) is not held and is not counted.
    """
    from motet.core.distributed.seats.registry import get_seat_registry

    registry = get_seat_registry()
    if registry.get(seat_id) is not None:
        return
    require_workspace_storage(tenant_id, registry=registry, what=seat_id)


def require_workspace_storage(tenant_id: str, *, registry: Any = None, what: str = "") -> None:
    """Raise ``WorkspaceStorageFull`` with the cause while the tenant's kept workspaces use all of its storage.

    The one check for a new kept workspace: its seat's first ensure, and
    a person's own workspace's create.
    """
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.seats.workspace_usage import kept_used_bytes
    from motet.core.seat.workspace_server import size_text
    from motet.core.tenancy.tenant_domains import effective_workspace_storage_bytes, get_tenant_domain

    tid = normalize_tenant_id(tenant_id)
    storage = effective_workspace_storage_bytes(get_tenant_domain(tid))
    used = kept_used_bytes(tid, (registry or get_seat_registry()).list(tenant_id=tid, role=WORKSPACE_ROLE))
    if used >= storage:
        logger.warning("workspace_storage_full", tenant_id=tid, workspace=what, used_bytes=used, storage_bytes=storage)
        raise WorkspaceStorageFull(
            f"this organization's workspaces hold {size_text(used)} of its {size_text(storage)}; reset a workspace "
            "or delete a conversation to make room for a new one")


def release_workspace_seat(*, seat_id: str, tenant_id: str, keep_memory: bool = True, generation: int = 0) -> Dict[str, Any]:
    """Release a workspace seat (``release_on_backend``: hibernated, else stopped with its volume); a fresh one is discarded.

    ``generation`` is the ensure this release belongs to; one a newer
    ensure has superseded does nothing. Serialized with the seat's ensure
    (the seat's own lock), so the check and the hibernate see one state.
    """
    with _TenantSeatLock(tenant_id, seat_id=seat_id, wait_seconds=_LINKED_SEAT_LOCK_WAIT_S,
                         ttl_seconds=_LINKED_SEAT_LOCK_TTL_S):
        return _release_workspace_seat_locked(seat_id=seat_id, tenant_id=tenant_id, keep_memory=keep_memory,
                                              generation=generation)


def _release_workspace_seat_locked(*, seat_id: str, tenant_id: str, keep_memory: bool, generation: int) -> Dict[str, Any]:
    from motet.core.distributed.seats.registry import get_seat_registry

    try:
        record = get_seat_registry().get(seat_id)
    except Exception as e:  # the release still goes ahead as a kept workspace's
        logger.warning("release_workspace_seat_record_unreadable", seat_id=seat_id, error=str(e))
        record = None
    if record is not None and is_fresh_workspace(record):
        # A fresh workspace is never kept: whoever releases it (a tenant's release, the roll) discards it.
        return _discard_workspace_seat_locked(seat_id=seat_id, tenant_id=tenant_id, generation=generation)
    return _release_linked_seat_locked("workspace", seat_id=seat_id, tenant_id=tenant_id, keep_memory=keep_memory,
                                       generation=generation)


def discard_workspace_seat(
    *, seat_id: str, tenant_id: str, generation: int = 0, wait_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Stop a workspace seat and forget its volume; its record is retired (a fresh workspace after its call).

    Under the seat's own lock, after the generation check: a discard a
    newer ensure has superseded does nothing. A seat the registry does not
    know is already gone. The volume is the record's; the backend's
    ``discard_seat`` never forgets a golden. ``wait_seconds`` is how long
    to wait for the lock (the idle pass waits none: a busy seat is the next
    pass's); a lock still held raises ``RuntimeError``.
    """
    wait = _LINKED_SEAT_LOCK_WAIT_S if wait_seconds is None else wait_seconds
    with _TenantSeatLock(tenant_id, seat_id=seat_id, wait_seconds=wait, ttl_seconds=_LINKED_SEAT_LOCK_TTL_S):
        return _discard_workspace_seat_locked(seat_id=seat_id, tenant_id=tenant_id, generation=generation)


def holds_memory_file(record: Any) -> bool:
    """A kept workspace or tenant Valkey hibernated with its memory: a warm version of its volume on the shelf.

    A release keeps one only when the guest named a running process (a
    workspace's managed processes, the tenant's Valkey); a workspace with
    none is ``stopped``, with no memory file.
    """
    from motet.core.distributed.seats.registry import STATE_HIBERNATED
    from motet.core.distributed.seats.roles import keeps_volume, snapshot_alias, volume_for

    return (record.state == STATE_HIBERNATED and keeps_volume(record)
            and snapshot_alias(record.snapshot_id) == f"{record.role}-{volume_for(record)}")


def drop_memory_file(*, seat_id: str, tenant_id: str, wait_seconds: float = 0.0) -> Dict[str, Any]:
    """Drop a hibernated seat's memory file and keep its volume: the record is ``stopped`` and wakes from the golden with it.

    Under the seat's own lock (an ensure waking it wins; a lock still held
    raises ``RuntimeError``). The host forgets the warm version, here and in
    the bucket. A record that woke or moved on meanwhile is left alone.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.seats.registry import get_seat_registry

    with _TenantSeatLock(tenant_id, seat_id=seat_id, wait_seconds=wait_seconds, ttl_seconds=_LINKED_SEAT_LOCK_TTL_S):
        registry = get_seat_registry()
        record = registry.get(seat_id)
        if record is None or not holds_memory_file(record):
            return {"success": True, "note": "no_memory_file", "seat_id": seat_id}
        snapshot_id = record.snapshot_id
        answer = get_lifecycle_service()._backend.forget_snapshot(snapshot_id)
        if not answer.get("success"):
            return {**answer, "seat_id": seat_id}
        registry.mark_stopped(seat_id, snapshot_id)
        logger.info("memory_file_dropped", seat_id=seat_id, role=record.role, tenant_id=tenant_id, snapshot_id=snapshot_id)
        return {"success": True, "seat_id": seat_id, "snapshot_id": snapshot_id, "outcome": OUTCOME_STOPPED}


# A delete waits this long for each workspace's lock (an ensure under way); the
# caller waits CONVERSATION_DISCARD_TIMEOUT_S for all of them.
_DELETE_LOCK_WAIT_S = 15.0


def discard_conversation_workspaces(*, tenant_id: str, conversation_ids: List[str]) -> Dict[str, Any]:
    """Discard every workspace of these deleted conversations, seat and volume; tombstones first, then their previews end.

    A person's own workspace attached to one is detached, not discarded.
    What people allowed the agent's own code to use in those conversations
    is forgotten (their Lockbox use records).

    The tombstones make an ensure for them refused and leave each discard
    that fails to the idle pass (``retire_idle_workspaces``), so a failure
    here is logged and retried, never left. Each discard is
    ``discard_workspace_seat`` with no generation (a delete is not tied to
    one ensure), waiting up to ``_DELETE_LOCK_WAIT_S`` for each seat's lock,
    so a call's ensure finishes first and the whole delete fits its caller's
    wait; a seat still held is the idle pass's. A running call loses its
    seat: its conversation is gone.
    """
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.seats.workspace_tombstones import mark_conversations_deleted
    from motet.core.execution.workspace_seat_client import end_previews

    tid = normalize_tenant_id(tenant_id)
    wanted = {str(c) for c in conversation_ids if c}
    report: Dict[str, Any] = {"success": True, "discarded": [], "errors": {}}
    if not wanted:
        return report
    mark_conversations_deleted(tid, wanted)
    end_previews(tid, sorted(wanted), "conversation_deleted")
    _detach_own_workspaces(tid, wanted)
    _forget_conversation_uses(tid, wanted)
    for record in get_seat_registry().list(role=WORKSPACE_ROLE):
        if record.tenant_id != tid or str((record.fields or {}).get("conversation_id") or "") not in wanted:
            continue
        try:
            answer = discard_workspace_seat(seat_id=record.seat_id, tenant_id=tid, wait_seconds=_DELETE_LOCK_WAIT_S)
        except RuntimeError as exc:  # its lock is held past the wait: the next idle pass retries it from the tombstone
            answer = {"success": False, "error": f"busy: {exc}"}
        if answer.get("success"):
            report["discarded"].append(record.seat_id)
        else:
            report["errors"][record.seat_id] = str(answer.get("error") or "discard failed")
    report["mcp_server_seats_discarded"] = _discard_conversation_mcp_server_seats(tid, wanted, report["errors"])
    if report["errors"]:
        report["success"] = False
        logger.error("conversation_workspaces_discard_failed", tenant_id=tid, conversation_ids=sorted(wanted),
                     discarded=report["discarded"], mcp_server_seats=report["mcp_server_seats_discarded"],
                     errors=report["errors"])
    else:
        logger.info("conversation_workspaces_discarded", tenant_id=tid, conversation_ids=sorted(wanted),
                    discarded=report["discarded"], mcp_server_seats=report["mcp_server_seats_discarded"])
    return report


def conversation_of_instance_key(instance_key: str) -> str:
    """The conversation an MCP instance key is scoped to (its ``:conversation:{id}`` suffix), or ""."""
    _, sep, conversation_id = str(instance_key or "").rpartition(":conversation:")
    return conversation_id if sep else ""


def _discard_conversation_mcp_server_seats(tenant_id: str, conversation_ids: Set[str], errors: Dict[str, str]) -> List[str]:
    """Discard the tenant's MCP server seats scoped to these deleted conversations; the seats that went.

    Running or hibernated, with their warm snapshots: a browser's snapshot
    holds that chat's pages, cookies and sessions. Instances of the tenant
    not scoped to a conversation, and other conversations' seats, are left
    alone. A failure is logged and added to ``errors`` under the seat id.
    """
    from motet.core.distributed.seats.registry import get_seat_registry

    discarded: List[str] = []
    try:
        records = get_seat_registry().list(tenant_id=tenant_id, role=MCP_SERVER_ROLE)
    except Exception as exc:
        logger.error("conversation_mcp_server_seats_unlisted", tenant_id=tenant_id,
                     conversation_ids=sorted(conversation_ids), error=str(exc), exc_info=True)
        errors["mcp_server_seats"] = f"seat records unreadable: {exc}"
        return discarded
    for record in records:
        if record.tenant_id != tenant_id or conversation_of_instance_key(record.instance_key) not in conversation_ids:
            continue
        try:
            answer = discard_mcp_server_seat(seat_id=record.seat_id, tenant_id=tenant_id,
                                             wait_seconds=_DELETE_LOCK_WAIT_S)
        except RuntimeError as exc:  # its lock is held past the wait (an ensure or a release under way)
            answer = {"success": False, "error": f"busy: {exc}"}
        except Exception as exc:
            logger.error("conversation_mcp_server_seat_discard_raised", tenant_id=tenant_id, seat_id=record.seat_id,
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
            answer = {"success": False, "error": str(exc)}
        if answer.get("success"):
            discarded.append(record.seat_id)
        else:
            errors[record.seat_id] = str(answer.get("error") or "discard failed")
    return discarded


def discard_mcp_server_seat(
    *, seat_id: str, tenant_id: str, wait_seconds: Optional[float] = None, hibernated_on: str = "",
) -> Dict[str, Any]:
    """Discard an MCP server seat for good, running or hibernated: the seat, its warm snapshot and its record go.

    Under the seat's own lock (an ensure or a release of it finishes
    first; a lock still held past ``wait_seconds`` raises ``RuntimeError``),
    through the backend's ``discard_seat``. A seat the registry does not
    know is already gone, a success. ``hibernated_on`` names the snapshot
    the caller judged the seat by (the idle pass's age rule): a seat that
    woke or hibernated again since is left alone (``note: moved_on``).
    """
    wait = _LINKED_SEAT_LOCK_WAIT_S if wait_seconds is None else wait_seconds
    with _TenantSeatLock(tenant_id, seat_id=seat_id, wait_seconds=wait, ttl_seconds=_LINKED_SEAT_LOCK_TTL_S):
        from motet.core.distributed.seats.lifecycle import get_lifecycle_service
        from motet.core.distributed.seats.registry import STATE_HIBERNATED, get_seat_registry

        record = get_seat_registry().get(seat_id)
        if record is None:
            return {"success": True, "note": "already_discarded", "seat_id": seat_id}
        if record.role != MCP_SERVER_ROLE or record.tenant_id != normalize_tenant_id(tenant_id):
            raise PermissionError(f"seat {seat_id!r} is not an MCP server seat of tenant {tenant_id!r}")
        if hibernated_on and (record.state != STATE_HIBERNATED or record.snapshot_id != hibernated_on):
            return {"success": True, "note": "moved_on", "seat_id": seat_id}
        answer = get_lifecycle_service()._backend.discard_seat(seat_id)
        logger.info("mcp_server_seat_discarded" if answer.get("success") else "mcp_server_seat_discard_failed",
                    seat_id=seat_id, tenant_id=record.tenant_id, state=record.state, instance_key=record.instance_key,
                    snapshot_id=record.snapshot_id or None, error=answer.get("error"))
        return {**answer, "seat_id": seat_id}


def _detach_own_workspaces(tenant_id: str, conversation_ids: Set[str]) -> None:
    """Detach a person's own workspace from deleted conversations; the workspace and its files stay its owner's.

    A detach that fails is logged; the idle pass drops attachments of
    tombstoned conversations.
    """
    from motet.core.distributed.seats.own_workspaces import detach

    try:
        detach(tenant_id, conversation_ids)
    except Exception as exc:
        logger.warning("own_workspaces_not_detached", tenant_id=tenant_id, conversation_ids=sorted(conversation_ids),
                       error=str(exc))


def _forget_conversation_uses(tenant_id: str, conversation_ids: Set[str]) -> None:
    """Forget what people allowed the agent's own code to use in deleted conversations (their Lockbox use records).

    A failure is logged: the conversations' workspaces are refused from
    their tombstones, so a record left behind allows nothing.
    """
    from motet.core.security.lockbox_uses import conversation_consumer, forget_consumers

    try:
        forget_consumers(tenant_id, [conversation_consumer(cid) for cid in conversation_ids])
    except Exception as exc:
        logger.error("conversation_uses_not_forgotten", tenant_id=tenant_id, conversation_ids=sorted(conversation_ids),
                     error=str(exc), error_type=type(exc).__name__, exc_info=True)


def _discard_workspace_seat_locked(*, seat_id: str, tenant_id: str, generation: int) -> Dict[str, Any]:
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.seats.registry import get_seat_registry

    registry = get_seat_registry()
    if registry.superseded(seat_id, generation):
        logger.info("discard_workspace_seat_superseded", seat_id=seat_id, generation=generation)
        return {"success": True, "note": "superseded_by_a_newer_ensure", "seat_id": seat_id}
    record = registry.get(seat_id)
    if record is None:
        return {"success": True, "note": "already_discarded", "seat_id": seat_id}
    if record.role != WORKSPACE_ROLE or record.tenant_id != normalize_tenant_id(tenant_id):
        raise PermissionError(f"seat {seat_id!r} is not a workspace of tenant {tenant_id!r}")
    volume_id = volume_for(record)
    answer = get_lifecycle_service()._backend.discard_seat(seat_id, volume_id)
    logger.info("workspace_seat_discarded" if answer.get("success") else "workspace_seat_discard_failed",
                seat_id=seat_id, tenant_id=record.tenant_id, volume_id=volume_id, fresh=is_fresh_workspace(record),
                error=answer.get("error"))
    if answer.get("success") and not is_fresh_workspace(record):
        # A discarded workspace (a reset, a deleted conversation) ends its keep-awake: the platform's mark now,
        # the record and the hold kept for it with its usage report.
        registry.end_keep_awake(seat_id)
        _forget_workspace_usage(record.tenant_id, seat_id)
    return {**answer, "seat_id": seat_id, "volume_id": volume_id}


def _forget_workspace_usage(tenant_id: str, seat_id: str) -> None:
    """Drop a discarded workspace's usage report, keep-awake record and hold; a report left behind is pruned by the
    idle pass, and a keep-awake record with no mark is inert."""
    from motet.core.distributed.seats import keep_awake
    from motet.core.distributed.seats.workspace_usage import forget_usage

    try:
        forget_usage(tenant_id, [seat_id])
        keep_awake.forget_holds(tenant_id, [seat_id])
    except Exception as exc:  # the discard stands; the idle pass prunes reports with no record
        logger.warning("workspace_usage_forget_failed", seat_id=seat_id, tenant_id=tenant_id, error=str(exc))


def _release_linked_seat_locked(kind: str, *, seat_id: str, tenant_id: str, keep_memory: bool, generation: int) -> Dict[str, Any]:
    """Release a linked seat (a workspace, an MCP server seat) through ``release_on_backend``; the caller holds its lock.

    ``keep_memory`` asks to keep its memory where its host can (an MCP
    server seat's ``warm``); without it the seat is stopped, and an MCP
    server seat, which keeps no volume, is discarded. ``generation`` is the ensure this
    release belongs to. Releases are kicked and may run late; one that a
    newer ensure has superseded does nothing, or it would release the seat
    under its new owner; one whose generation cannot be read fails
    (``generation_unknown``) for the same reason.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    try:
        from motet.core.distributed.seats.registry import get_seat_registry

        if get_seat_registry().superseded(seat_id, generation):
            logger.info(f"release_{kind}_seat_superseded", seat_id=seat_id, generation=generation)
            return {"success": True, "note": "superseded_by_a_newer_ensure", "seat_id": seat_id}
    except Exception as e:
        # Without the check this release could put away the seat a newer
        # ensure just woke for its new owner; the next release tries again.
        logger.warning(f"release_{kind}_seat_generation_check_failed", seat_id=seat_id, generation=generation,
                       error=str(e), exc_info=True)
        return {"success": False, "note": "generation_unknown", "seat_id": seat_id,
                "error": f"the seat's ensure generation could not be read: {e}"}

    return release_on_backend(get_lifecycle_service()._backend, seat_id, tenant_id, keep_memory=keep_memory)


def mcp_server_seat_id(instance_key: str, tenant_id: str) -> str:
    """Host seat id for a tenant's MCP instance's MCP server seat (stable per tenant and instance key).

    The tenant is part of the id: some instance keys (discovery instances)
    are the same in every tenant, and one id would make two tenants' seats
    one registry record.
    """
    import hashlib

    if not tenant_id:
        raise ValueError("an MCP server seat belongs to a tenant")
    return f"mcp_{hashlib.sha256(f'{tenant_id}:{instance_key}'.encode('utf-8')).hexdigest()[:10]}"


class McpServerVersion(NamedTuple):
    """An mcp bundle version's server as a seat runs it."""

    disk: str  # the exported image's disk, or a remote version's marker
    size_class: str  # the class the tenant's install runs it in (``seat_settings.effective_seat_size``)
    exec_image: str  # the pinned image (a Docker seat runs it); "" for a remote version


def mcp_server_version(
    *, tenant_id: str, service_id: str, bundle_publisher: str, bundle_version: str,
) -> McpServerVersion:
    """The disk, size class and pinned image of an mcp bundle version's server that ``tenant_id`` may run.

    The tenant runs a version it has installed, or one whose publish it
    lists (the publisher's listing tenant: the publisher itself, or the
    operator tenant for the platform's publishes). The disk is the version's
    pinned server image exported at publish (``bundle_disk_name``), and the
    image is the one a Docker seat runs; a
    remote server's version has no image and names its marker instead
    (``remote_servers.seat_marker``: no disk is bound and the seat runs the
    bridge from its own root). The size class is the one the tenant's
    install chose, at or above the version's ``resources.min_size``
    (``seat_settings.effective_seat_size``; the listing tenant without an
    install runs the version's own). Raises ``PermissionError``
    for a version the tenant may not run and ``RuntimeError`` for an image
    server's version with no pinned image.
    """
    from motet.core.bundles import bundle_registry as registry
    from motet.core.bundles.hosting import bundle_disk_name
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.tenant_keys import normalize_tenant_id
    from motet_sdk.bundle_types import TYPE_MCP, declared_type

    redis_client = get_sync_redis_client()
    tenant, publisher = normalize_tenant_id(tenant_id), normalize_tenant_id(bundle_publisher)
    install = next((
        i for i in registry.list_installs(redis_client, tenant)
        if i.name == service_id and normalize_tenant_id(i.publisher) == publisher and i.bundle_version == bundle_version
    ), None)
    installed = install is not None
    from motet.core.bundles.mcp_listing import listing_tenant

    if not (installed or tenant == listing_tenant(publisher)):
        logger.warning("mcp_server_version_refused", tenant_id=tenant, service_id=service_id,
                       bundle_publisher=publisher, bundle_version=bundle_version)
        raise PermissionError(f"tenant {tenant!r} has not installed {publisher}'s {service_id} {bundle_version} "
                              "and does not list its publish")
    record = (registry.get_package(redis_client, tenant, service_id, bundle_version)
              or registry.get_package(redis_client, publisher, service_id, bundle_version))
    catalog = dict(record.catalog or {}) if record is not None else {}
    server = dict(catalog.get("server") or {})
    from motet.core.bundles.seat_settings import effective_seat_size

    size_class = effective_seat_size(catalog, install.seats if install is not None else None)
    from motet.core.mcp.remote_servers import is_remote, seat_marker

    if declared_type(catalog) == TYPE_MCP and is_remote(server):
        return McpServerVersion(seat_marker(bundle_version), size_class, "")
    image = str(server.get("exec_image") or "")
    if declared_type(catalog) != TYPE_MCP or "@sha256:" not in image:
        raise RuntimeError(f"{publisher}'s {service_id} {bundle_version} is not an mcp bundle version with a pinned image")
    return McpServerVersion(bundle_disk_name(image), size_class, image)


def ensure_mcp_server_seat(
    *, service_id: str, instance_key: str, tenant_id: str,
    bundle_publisher: str = "", bundle_version: str = "", warm: bool = True, entry_revision: str = "",
) -> Dict[str, Any]:
    """Wake the MCP server seat serving ``instance_key`` and return its id and its link's secret.

    On Firecracker or Docker. The seat serves its own stream link; the
    answer's ``link`` carries the secret of this life, from which the
    caller derives the link's key. ``attach`` is True when the seat came
    back from its warm snapshot (its server survived). The seat runs the
    mcp bundle version ``bundle_version`` names, from its own disk on the
    generic golden of its size class (``mcp_server_version`` checks the
    tenant may run it); a request that names no version is refused
    (ValueError), and so is one for a server the tenant's operator
    disabled (``ServerDisabled``). ``warm`` (the service's ``x-seat.warm``)
    is recorded on the seat (``mcp_server_keeps_memory``) for its release.
    ``entry_revision`` is the revision of the caller's lockbox entry the
    server is about to be started with (a running seat replaces its server
    in place when it differs); it is kept on the seat's record
    (``mcp_server_entry_revision``), where the idle pass compares it with
    the entry's row. "" for a server that acts as no person.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.mcp.server_control import refuse_disabled

    if not bundle_version:
        raise ValueError(f"an MCP server seat runs an mcp bundle version: {service_id!r} names none")
    backend = get_lifecycle_service()._backend
    refuse_disabled(tenant_id, service_id)
    version = mcp_server_version(tenant_id=tenant_id, service_id=service_id,
                                 bundle_publisher=bundle_publisher, bundle_version=bundle_version)
    seat_id = mcp_server_seat_id(instance_key, tenant_id)
    from motet.core.distributed.seats.seat_budget import budget_claim

    with _TenantSeatLock(tenant_id, seat_id=seat_id, wait_seconds=_LINKED_SEAT_LOCK_WAIT_S,
                         ttl_seconds=_LINKED_SEAT_LOCK_TTL_S):
        # Under the seat's lock, so the seat's own state is settled: a running seat passes, another waits its turn.
        with budget_claim(tenant_id, seat_id, role="mcp_server", size_class=version.size_class, what=service_id):
            return _ensure_mcp_server_seat_locked(backend, seat_id, service_id=service_id, instance_key=instance_key,
                                                  tenant_id=tenant_id, version=version, warm=warm,
                                                  entry_revision=entry_revision)


def _ensure_mcp_server_seat_locked(
    backend: Any, seat_id: str, *, service_id: str, instance_key: str, tenant_id: str,
    version: McpServerVersion, warm: bool = True, entry_revision: str = "",
) -> Dict[str, Any]:
    # The seat serves its own link from Valkey streams: its start gives it a lease and the gateway.
    options: Dict[str, Any] = {"service_id": service_id, "instance_key": instance_key,
                               "bundle_disk": version.disk, "size_class": version.size_class,
                               "exec_image": version.exec_image, "warm": bool(warm), "stream_link": True}
    _discard_released_seat_of_another_class(backend, seat_id, tenant_id, version.size_class)
    result = start_gated(backend, SeatStart(role="mcp_server", seat_id=seat_id, tenant_id=tenant_id, options=options))
    if not result.get("success"):
        raise RuntimeError(f"MCP server seat {seat_id} for {service_id} did not start: {result.get('error')}")
    snapshot_id = str(result.get("snapshot_id") or "")
    generation = 0
    try:
        from motet.core.distributed.seats.registry import get_seat_registry

        record = get_seat_registry().get(seat_id)
        generation = record.generation if record is not None else 0
    except Exception as e:  # the registry only guards; the seat is up
        logger.warning("ensure_mcp_server_seat_generation_unknown", seat_id=seat_id, error=str(e))
    if entry_revision:
        _record_entry_revision(seat_id, service_id, entry_revision)
    return {
        "seat_id": seat_id,
        "generation": generation,
        "service_id": service_id,
        "instance_key": instance_key,
        "snapshot_id": snapshot_id,
        "attach": snapshot_id.startswith(f"mcp-server-{service_id}-i-"),
        "link": result.get("link"),
        # The host's breakdown of the start, and the start request's own seconds on a Firecracker host.
        "timings": result.get("timings"),
        "wake_seconds": result.get("wake_seconds"),
    }


def _record_entry_revision(seat_id: str, service_id: str, entry_revision: str) -> None:
    """Keep on the seat's record the revision of the lockbox entry its server is started with. Never raises.

    Written at every ensure that names one, so a seat whose server is
    replaced in place for a new revision carries the new one. A write that
    fails is logged and the ensure stands: the idle pass may then discard
    the seat for a token it no longer holds, and the next call starts it again.
    """
    try:
        from motet.core.distributed.seats.registry import get_seat_registry
        from motet.core.distributed.seats.roles import MCP_ENTRY_REVISION_FIELD

        get_seat_registry().set_fields(seat_id, {MCP_ENTRY_REVISION_FIELD: entry_revision})
    except Exception as e:
        logger.warning("ensure_mcp_server_seat_entry_revision_not_recorded", seat_id=seat_id, service_id=service_id,
                       error=str(e), error_type=type(e).__name__, exc_info=True)


def release_mcp_server_seat(*, seat_id: str, tenant_id: str, keep_memory: bool = True, generation: int = 0) -> Dict[str, Any]:
    """Hibernate (warm snapshot) or terminate an MCP server seat.

    ``generation`` is the ensure this release belongs to. A release may
    run late; one that a newer ensure has superseded does nothing, or it
    would hibernate the seat under the workers that now use it. Serialized
    with the seat's ensure (the seat's own lock).
    """
    with _TenantSeatLock(tenant_id, seat_id=seat_id, wait_seconds=_LINKED_SEAT_LOCK_WAIT_S,
                         ttl_seconds=_LINKED_SEAT_LOCK_TTL_S):
        return _release_mcp_server_seat_locked(seat_id=seat_id, tenant_id=tenant_id, keep_memory=keep_memory,
                                               generation=generation)


def _release_mcp_server_seat_locked(*, seat_id: str, tenant_id: str, keep_memory: bool, generation: int) -> Dict[str, Any]:
    return _release_linked_seat_locked("mcp_server", seat_id=seat_id, tenant_id=tenant_id, keep_memory=keep_memory,
                                       generation=generation)


# --- hosted bundle seats (ADR-0157) ------------------------------------------

from motet.core.distributed.seats.registry import BUNDLE_SEAT_ROLE, DEVICE_BROKER_SEAT_ROLE, MEDIA_SEAT_ROLE  # noqa: E402, F401  (re-exported)


def _ensure_shared_bundles(tenant_id: str) -> None:
    """Before a tenant's seat starts: give the tenant the platform's shared bundles it lacks. Never raises.

    The seat loads what its tenant's registry names, so a tenant the
    platform has not installed for yet would start with none of them.
    Each bundle installed here gets the tenant's discovery entries from a
    ``core.propagate_bundle`` sent without waiting, so the seat's start
    does not wait on the embedding.

    Whether anything is missing is asked first, portal-aware
    (``shared_installs_current``): that read may wait for the tenant's
    Valkey to wake, and it must not hold the worker's loop while it does.
    Only a tenant that is behind takes the install path.
    """
    try:
        from motet.core.bundles.bundle_registry_ops import ensure_shared_installs, shared_installs_current
        from motet.core.distributed.redis_manager import get_portal_redis_client, get_sync_redis_client

        # The usual answer is that nothing changed, and asking it is this seat start's first read of the tenant's
        # own Valkey, which waits while a sleeping one wakes. Through the portal that wait leaves the worker's
        # loop to the other wakes; on a blocking client every wake on this worker waited with it.
        if shared_installs_current(get_portal_redis_client("shared_installs"), tenant_id):
            return
        installed = ensure_shared_installs(get_sync_redis_client(), tenant_id)
    except Exception as e:
        logger.error("ensure_shared_bundles_failed", tenant_id=tenant_id, error=str(e),
                     error_type=type(e).__name__, exc_info=True)
        return
    for bundle_id in installed:
        _send_shared_discovery(tenant_id, bundle_id)


def _send_shared_discovery(tenant_id: str, bundle_id: str) -> None:
    """Have the platform write ``tenant_id``'s discovery entries for shared bundle ``bundle_id``. Never raises."""
    try:
        from motet.core.bundles.deploy import propagate_bundle
        from motet.core.bundles.deploy_models import PropagateBundleData
        from motet.core.security.system_principals import SYSTEM_PRINCIPAL_SHARED_INSTALLS
        from motet.core.workers.command_invoker import new_global_invoker

        command = propagate_bundle(
            task_id=str(uuid.uuid4()), conversation_id=f"shared-installs-{tenant_id}", tenant_id=PLATFORM_TENANT_ID,
            principal_id=SYSTEM_PRINCIPAL_SHARED_INSTALLS,
            data=PropagateBundleData(bundle_id=bundle_id, tenant_ids=[tenant_id]),
        )
        new_global_invoker.send(command)
    except Exception as e:
        logger.error("shared_bundle_discovery_send_failed", tenant_id=tenant_id, bundle_id=bundle_id, error=str(e),
                     error_type=type(e).__name__, exc_info=True)


def bundle_seat_id(tenant_id: str, bundle_id: str) -> str:
    """The first seat of ``tenant_id`` for hosted bundle ``bundle_id`` (index 0): stable, so an ensure finds it again."""
    digest = hashlib.sha256(f"{tenant_id}:{bundle_id}".encode("utf-8")).hexdigest()[:10]
    return f"bundle_{digest}"


def bundle_seat_ids(tenant_id: str, bundle_id: str, count: int) -> List[str]:
    """The ids of ``tenant_id``'s first ``count`` seats for ``bundle_id``: index 0 is ``bundle_seat_id``, the rest hash their index in."""
    ids = [bundle_seat_id(tenant_id, bundle_id)]
    for index in range(1, max(1, int(count or 1))):
        digest = hashlib.sha256(f"{tenant_id}:{bundle_id}:{index}".encode("utf-8")).hexdigest()[:10]
        ids.append(f"bundle_{digest}")
    return ids


def bundle_seat_records(tenant_id: str, bundle_id: str, *, state: Optional[str] = None) -> List[Any]:
    """The registry records of ``tenant_id``'s seats for ``bundle_id`` (any index; ``state`` narrows them), index 0 first."""
    from motet.core.distributed.seats.registry import get_seat_registry

    tid, bid = normalize_tenant_id(tenant_id), (bundle_id or "").strip().lower()
    records = [r for r in get_seat_registry().list(tenant_id=tid, role=BUNDLE_SEAT_ROLE, state=state)
               if str((r.fields or {}).get("bundle_id") or "").strip().lower() == bid]
    first = bundle_seat_id(tid, bid)
    return sorted(records, key=lambda r: (r.seat_id != first, r.seat_id))


def _installed_bundle_seat_count(tenant_id: str, bundle_id: str) -> int:
    """How many seats the tenant's install of ``bundle_id`` runs (1 when the install names none)."""
    from motet.core.bundles.seat_settings import installed_seat_count
    from motet.core.distributed.redis_manager import get_sync_redis_client

    return installed_seat_count(get_sync_redis_client(), tenant_id, bundle_id)


def _bundle_seat_pin(bundle_id: str, tenant_id: str) -> Tuple[str, str]:
    """The pinned worker image and the namespace of the version of hosted bundle ``bundle_id`` ``tenant_id`` runs.

    Raises when the version has no pinned image or no namespace.
    """
    from motet.core.bundles.bundle_catalog import _get_catalog
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet_sdk.bundle_types import declared_namespace

    catalog = _get_catalog(get_sync_redis_client(), bundle_id, owner=tenant_id) or {}
    ref = str((catalog.get("exec") or {}).get("worker_image_ref") or "").strip()
    if "@sha256:" not in ref:
        raise RuntimeError(f"bundle {bundle_id!r} has no pinned worker image; publish it as a hosted bundle")
    namespace = declared_namespace(catalog)
    if not namespace:
        raise RuntimeError(f"bundle {bundle_id!r} has no namespace; publish it again")
    return ref, namespace


def ensure_bundle_seat(
    *,
    tenant_id: str,
    bundle_id: str,
    requested_by: Optional[str] = None,
    wait_timeout_seconds: float = 90.0,
) -> Dict[str, Any]:
    """Start or wake ``tenant_id``'s seats for hosted bundle ``bundle_id`` and wait until they take work.

    As many seats as the install runs (``installed_seat_count``: 1 unless a
    tools package's install chose more, up to its ``max_seats``), started
    side by side, each from the pinned image in the bundle's catalog and
    under its own lock. Each seat has its own warm snapshot. The first seat
    (index 0) must start; an extra that does not is reported in ``errors``
    and the package runs on the seats that did. Seats past the count (a
    lower count was chosen) are retired. The router spreads the bundle's
    commands over every seat that serves ``bundle:<id>``.

    A seat on the same pin is kept (running, it reloads the new code in
    place); a seat on another pin, running or released, is re-minted by the
    backend on the new pin (Docker: its pair removed; Firecracker:
    terminated, its warm snapshot dropped, started from the golden on the
    new packages disk), so the bundle process imports the new packages.
    Each seat is serialized on its own lock (``_TenantSeatLock`` with
    ``seat_id``), so a release cannot release a seat this call is starting;
    the tenant's other seats, and a release of its workers, do not wait
    for it. The answer is index 0's start, with ``seats`` (the seats that
    started), ``errors`` (the extras that did not) and ``retired``.
    """
    from motet.core.bundles import registry_views
    from motet.core.bundles.hosting import catalog_is_hosted
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    tid = normalize_tenant_id(tenant_id)
    bid = (bundle_id or "").strip().lower()
    domain = _tenant_domain(tid)
    if domain is None:
        raise RuntimeError(f"Tenant {tid!r} has no compute domain; provision it before ensuring a bundle seat")
    if not catalog_is_hosted(registry_views.catalog(get_sync_redis_client(), bid, tid)):
        raise RuntimeError(f"tenant {tid!r} has no install of bundle {bid!r} with code to host")
    backend = get_lifecycle_service()._backend
    seat_ids = bundle_seat_ids(tid, bid, _installed_bundle_seat_count(tid, bid))

    def _one(seat_id: str) -> Dict[str, Any]:
        with _TenantSeatLock(tid, seat_id=seat_id, wait_seconds=wait_timeout_seconds,
                             ttl_seconds=int(wait_timeout_seconds * 3) + 60):
            if seat_id == seat_ids[0]:
                return _start_bundle_seat_locked(tid, bid, backend, domain, seat_id=seat_id,
                                                 wait_timeout_seconds=wait_timeout_seconds)
            # An extra seat is started on demand: it starts only within the organization's seat budget.
            from motet.core.bundles.seat_settings import installed_seat_size
            from motet.core.distributed.seats.seat_budget import budget_claim

            with budget_claim(tid, seat_id, role=BUNDLE_SEAT_ROLE, what=bid,
                              size_class=installed_seat_size(get_sync_redis_client(), tid, bid)):
                return _start_bundle_seat_locked(tid, bid, backend, domain, seat_id=seat_id,
                                                 wait_timeout_seconds=wait_timeout_seconds)

    # One seat starts here (a failure raises as it is); several start side by side, the first
    # claimed (never refused) while they start, so the extras' budget check counts it.
    if len(seat_ids) == 1:
        outcomes: List[Any] = [_one(seat_ids[0])]
    else:
        from motet.core.bundles.seat_settings import installed_seat_size
        from motet.core.distributed.seats.seat_budget import budget_claim

        with budget_claim(tid, seat_ids[0], role=BUNDLE_SEAT_ROLE, what=bid, refuse=False,
                          size_class=installed_seat_size(get_sync_redis_client(), tid, bid)):
            outcomes = portal_run_many(_one, [(seat_id,) for seat_id in seat_ids])
    first = outcomes[0]
    errors: Dict[str, str] = {}
    started: List[str] = []
    for seat_id, outcome in zip(seat_ids, outcomes):
        if isinstance(outcome, BaseException):
            errors[seat_id] = f"{type(outcome).__name__}: {outcome}"
            logger.error("ensure_bundle_seat_failed", tenant_id=tid, bundle_id=bid, seat_id=seat_id,
                         index=seat_ids.index(seat_id), error=errors[seat_id])
        else:
            started.append(seat_id)
    retired = _retire_surplus_bundle_seats(tid, bid, seat_ids, backend, wait_timeout_seconds=wait_timeout_seconds)
    publish_now("ensure_bundle_seat", tenant_id=tid)
    if isinstance(first, BaseException):
        raise first
    out = dict(first)
    out.update(seats=started, errors=errors, retired=retired)
    logger.info("ensure_bundle_seat_completed", tenant_id=tid, bundle_id=bid, seat_id=out["worker_id"],
                seats=started, failed=sorted(errors), retired=retired,
                method=out["start"].get("method"), reminted=out["start"].get("reminted") or "",
                requested_by=requested_by)
    return out


def _retire_surplus_bundle_seats(
    tid: str, bid: str, wanted: List[str], backend: Any, *, wait_timeout_seconds: float,
) -> List[str]:
    """Discard ``tid``'s seats for ``bid`` that ``wanted`` no longer names (a lower count); the seats retired.

    Each under its own lock. A seat that cannot be retired now is logged
    and left for the next ensure.
    """
    from motet.core.distributed.worker_readiness import get_readiness_service

    try:
        surplus = [r.seat_id for r in bundle_seat_records(tid, bid) if r.seat_id not in set(wanted)]
    except Exception as exc:
        logger.warning("bundle_seat_surplus_lookup_failed", tenant_id=tid, bundle_id=bid, error=str(exc))
        return []
    retired: List[str] = []
    for seat_id in surplus:
        try:
            with _TenantSeatLock(tid, seat_id=seat_id, wait_seconds=wait_timeout_seconds,
                                 ttl_seconds=int(wait_timeout_seconds * 3) + 60):
                _leave_routing(tid, [seat_id], "retire_surplus_bundle_seat")
                answer = backend.discard_seat(seat_id)
                if not answer.get("success"):
                    raise RuntimeError(answer.get("error") or "discard failed")
                _retire_row(get_readiness_service(), seat_id)
            retired.append(seat_id)
        except Exception as exc:
            logger.error("bundle_seat_surplus_retire_failed", tenant_id=tid, bundle_id=bid, seat_id=seat_id,
                         error=str(exc), error_type=type(exc).__name__, exc_info=True)
    if retired:
        logger.info("bundle_seat_surplus_retired", tenant_id=tid, bundle_id=bid, seats=retired)
    return retired


def retire_surplus_bundle_seats(*, tenant_id: str, bundle_id: str, wait_timeout_seconds: float = 60.0) -> List[str]:
    """Discard the seats of ``tenant_id``'s ``bundle_id`` past its install's count, running or released; the seats retired."""
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    tid, bid = normalize_tenant_id(tenant_id), (bundle_id or "").strip().lower()
    wanted = bundle_seat_ids(tid, bid, _installed_bundle_seat_count(tid, bid))
    retired = _retire_surplus_bundle_seats(tid, bid, wanted, get_lifecycle_service()._backend,
                                           wait_timeout_seconds=wait_timeout_seconds)
    if retired:
        publish_now("retire_surplus_bundle_seats", tenant_id=tid)
    return retired


def discard_bundle_seat(
    *,
    tenant_id: str,
    bundle_id: str,
    requested_by: Optional[str] = None,
    wait_timeout_seconds: float = 60.0,
) -> Dict[str, Any]:
    """Remove ``tenant_id``'s seats for ``bundle_id`` for good: the bundle was withdrawn.

    Every seat of the bundle (each index the registry holds, and index 0
    when it holds none) leaves routing, the backend discards it (running or
    released, with its warm snapshot), and its roster row is retired. Each
    is serialized on its own lock. A seat that never started is already
    retired. ``worker_id`` is index 0; ``retired`` lists every seat.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.worker_readiness import get_readiness_service

    tid = normalize_tenant_id(tenant_id)
    bid = (bundle_id or "").strip().lower()
    if not tid or not bid:
        raise ValueError("retiring a bundle seat needs a tenant and a bundle")
    backend = get_lifecycle_service()._backend
    first = bundle_seat_id(tid, bid)
    seat_ids = [first] + [r.seat_id for r in bundle_seat_records(tid, bid) if r.seat_id != first]
    answers: Dict[str, Dict[str, Any]] = {}
    for seat_id in seat_ids:
        with _TenantSeatLock(tid, seat_id=seat_id, wait_seconds=wait_timeout_seconds,
                             ttl_seconds=int(wait_timeout_seconds * 3) + 60):
            # Out of routing first, as a release does: nothing new is sent to a seat that is leaving.
            _leave_routing(tid, [seat_id], "discard_bundle_seat")
            answer = backend.discard_seat(seat_id)
            if not answer.get("success"):
                raise RuntimeError(answer.get("error") or f"failed to retire bundle seat {seat_id}")
            _retire_row(get_readiness_service(), seat_id)
            answers[seat_id] = answer
    publish_now("discard_bundle_seat", tenant_id=tid)
    logger.info("discard_bundle_seat_completed", tenant_id=tid, bundle_id=bid, seat_id=first, seats=seat_ids,
                method=answers[first].get("method"), requested_by=requested_by)
    return {"tenant_id": tid, "bundle_id": bid, "worker_id": first, "retire": answers[first], "retired": seat_ids}


def _start_bundle_seat_locked(
    tid: str, bid: str, backend: Any, domain: Any, *, seat_id: str, wait_timeout_seconds: float,
) -> Dict[str, Any]:
    """Start or wake one of the bundle's seats (``seat_id``) and wait until it advertises its bundle; the caller holds that seat's lock."""
    from motet.core.workers.components import bundle_component

    from motet.core.bundles.seat_settings import installed_seat_size
    from motet.core.distributed.redis_manager import get_sync_redis_client

    image_ref, namespace = _bundle_seat_pin(bid, tid)
    # The class the tenant's install runs the bundle in (its choice, at or above the version's minimum).
    size_class = installed_seat_size(get_sync_redis_client(), tid, bid)

    # The seat's record carries its namespace: the gateway grants that namespace's state.
    start = SeatStart(role=BUNDLE_SEAT_ROLE, seat_id=seat_id, tenant_id=tid,
                      concurrency=int(getattr(domain, "slots_per_worker", 0) or 0),
                      options={"bundle_id": bid, "image_ref": image_ref, "namespace": namespace,
                               "size_class": size_class})
    answer = _start_side_seat_locked(
        tid, seat_id, backend, lambda: start_gated(backend, start),
        component=bundle_component(bid), wait_timeout_seconds=wait_timeout_seconds,
    )
    return {"tenant_id": tid, "bundle_id": bid, "worker_id": seat_id, "image_ref": image_ref,
            "path": answer.get("note") or answer.get("method"), "start": answer}


def _start_side_seat_locked(
    tid: str, seat_id: str, backend: Any, start: Callable[[], Dict[str, Any]], *, component: str,
    wait_timeout_seconds: float,
) -> Dict[str, Any]:
    """Start or wake a side seat (bundle, media, device broker) and wait until it serves ``component``; its start answer.

    A seat its host runs but routing skips is drained and started again
    (``_restart_unrouted_side_seat``). The caller holds the seat's own lock.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    def _start() -> Dict[str, Any]:
        started = start()
        if not started.get("success"):
            raise RuntimeError(started.get("error") or f"failed to start seat {seat_id}")
        return started

    answer = _start()
    if answer.get("note") == "already_running" and not _routable_now(seat_id):
        answer = _restart_unrouted_side_seat(tid, seat_id, backend, _start)
    info = _wait_for_ready(seat_id, timeout_seconds=wait_timeout_seconds)
    if component not in set(getattr(info, "serves", None) or ()):
        raise RuntimeError(f"seat {seat_id} is ready but does not serve {component}")
    get_lifecycle_service()._stamp_lifecycle(seat_id, answer)
    return answer




def _routable_now(seat_id: str) -> bool:
    """Whether the seat's roster row says it takes work now (one read, no wait)."""
    from motet.core.distributed.worker_readiness import get_readiness_service

    return _routable(get_readiness_service().get_worker_info(seat_id))


def _restart_unrouted_side_seat(
    tid: str, seat_id: str, backend: Any, start: Callable[[], Dict[str, Any]],
) -> Dict[str, Any]:
    """A side seat its host runs but routing skips: drained (its hibernate finishes what it holds) and started again.

    Under the seat's own lock nothing else is changing it, so a running seat
    without a routable row is not on its way up: a drain failed part way (the
    guest stopped reading, then the host could not finish), or a release could
    not put it back. Waiting for its row would wait for nothing. The new
    start's answer; raises when the drain fails.
    """
    from motet.core.distributed.worker_readiness import get_readiness_service

    readiness = get_readiness_service()
    logger.warning("side_seat_running_unrouted", seat_id=seat_id, tenant_id=tid,
                   state=_state_value(readiness.get_worker_info(seat_id)) or "no row")
    outcome, drained = _drain(backend, seat_id, tid)
    if not drained.get("success"):
        raise RuntimeError(f"seat {seat_id} runs but takes no work, and its release failed: "
                           f"{drained.get('error') or 'no answer'}")
    _retire_row(readiness, seat_id)
    return start()


def release_side_seats(
    tenant_id: str, backend: Any, *, role: str = "", seat_id: str = "", timings: Optional[Dict[str, float]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Release ``tenant_id``'s running side seats, role by role in ``release_order``: hibernated where their host can, else discarded.

    One report per side role, keyed by its name (``released``, ``outcomes``,
    ``errors``, ``kept``, ``rewoken``); ``role`` and ``seat_id`` narrow it to
    one role or one seat. Each seat is released under its own lock, taken
    without waiting: a seat whose ensure is under way is in use, so it stays
    up (``kept``) and the idle sweep releases it later. A command that
    reached a seat's stream while it was released wakes it again under the
    same lock (``rewoken``), with the role's own start. ``timings`` gets
    each role's seconds under its ``report_key``.
    """
    reports: Dict[str, Dict[str, Any]] = {}
    for spec in SIDE_RELEASE_ROLES:
        if role and spec.name != role:
            continue
        started = time.monotonic()
        reports[spec.name] = _release_side_role(tenant_id, backend, spec.name, rewake=_side_rewake(spec, tenant_id, backend),
                                                seat_id=seat_id)
        if timings is not None:
            timings[spec.report_key] = round(time.monotonic() - started, 2)
        if reports[spec.name].get("errors"):
            logger.warning("tenant_release_side_seats_failed", tenant_id=tenant_id, role=spec.name,
                           errors=reports[spec.name]["errors"])
    return reports


def _side_rewake(spec: SeatRoleSpec, tenant_id: str, backend: Any) -> Callable[[Any], Any]:
    """How a side seat of ``spec`` starts again after a command raced its release: the bundle start, else the on-demand one."""
    if spec.name == BUNDLE_SEAT_ROLE:
        return lambda record: _rewake_bundle_seat(tenant_id, record, backend)
    return lambda record: _rewake_on_demand_seat(spec, tenant_id, record, backend)


def _release_side_role(
    tenant_id: str, backend: Any, role: str, *, rewake: Callable[[Any], Any], seat_id: str = "",
) -> Dict[str, Any]:
    """Release every running seat of ``role`` (a side seat role) of ``tenant_id`` (only ``seat_id`` when named), each under its own lock if free.

    ``released`` lists the seats released and ``outcomes`` what happened to each.
    """
    from motet.core.distributed.seats.registry import STATE_RUNNING, get_seat_registry

    result: Dict[str, Any] = {"released": [], "errors": {}}
    try:
        # Every host's: a fleet routes each release to the seat's own host.
        records = get_seat_registry().list(tenant_id=tenant_id, role=role, state=STATE_RUNNING)
        if seat_id:
            records = [r for r in records if r.seat_id == seat_id]
    except Exception as exc:
        logger.warning(f"{role}_seats_lookup_failed", tenant_id=tenant_id, error=str(exc))
        result["errors"]["_lookup"] = str(exc)
        return result
    for record in records:
        with _seat_lock_if_free(tenant_id, record.seat_id) as free:
            if not free:
                result.setdefault("kept", []).append(record.seat_id)
                logger.info(f"{role}_seat_release_skipped_ensure_in_progress", seat_id=record.seat_id, tenant_id=tenant_id)
                continue
            _release_side_seat_locked(tenant_id, record, backend, result, rewake=lambda: rewake(record))
    if result.get("rewoken"):
        publish_now(f"release_{role}_seats_rewoken", tenant_id=tenant_id)
    return result


def _release_side_seat_locked(
    tenant_id: str, record: Any, backend: Any, result: Dict[str, Any], *, rewake: Callable[[], Any],
) -> None:
    """Release one side seat into ``result``; the caller holds the seat's own lock."""
    from motet.core.distributed.worker_readiness import get_readiness_service

    # Out of routing before it stops, still reading its stream meanwhile.
    _leave_routing(tenant_id, [record.seat_id], f"release_{record.role}_seats")
    outcome, answer = _drain(backend, record.seat_id, tenant_id)
    if not answer.get("success"):
        result["errors"][record.seat_id] = str(answer.get("error") or "release failed")
        _back_to_routing(tenant_id, [record.seat_id])
        return
    result.setdefault("outcomes", {})[record.seat_id] = outcome
    _retire_row(get_readiness_service(), record.seat_id)
    waiting = unread_commands(record.seat_id)
    if not waiting:
        result["released"].append(record.seat_id)
        return
    # A command reached the seat's stream while it was released. The seat keeps
    # its id, so a wake reads it; re-routing would mean opening a
    # tenant's encrypted payload.
    result.setdefault("rewoken", []).append(record.seat_id)
    logger.warning("side_seat_release_raced_commands", seat_id=record.seat_id, role=record.role, tenant_id=tenant_id,
                   unread=waiting)
    try:
        rewake()
    except Exception as exc:
        logger.error("side_seat_rewake_failed", seat_id=record.seat_id, role=record.role, error=str(exc),
                     exc_info=True)
        result["errors"][record.seat_id] = f"{waiting} command(s) arrived while it was released; the wake failed: {exc}"


def _rewake_bundle_seat(tenant_id: str, record: Any, backend: Any) -> None:
    """Start a released bundle seat (any index, by its own id) again; the caller holds the seat's own lock."""
    bundle_id = str((record.fields or {}).get("bundle_id") or "")
    if not bundle_id:
        raise RuntimeError(f"seat {record.seat_id} has no bundle_id on its record")
    domain = _tenant_domain(tenant_id)
    if domain is None:
        raise RuntimeError(f"tenant {tenant_id!r} has no compute domain")
    _start_bundle_seat_locked(tenant_id, bundle_id, backend, domain, seat_id=record.seat_id, wait_timeout_seconds=90.0)




# --- on-demand side seats: media (core.media) and the device broker (core.device) ---
#
# The roles come from the role table (``ON_DEMAND_ROLES``): each names its
# component, the tenant's seat ids and the start's sizing. ``ensure_media_seats``
# and ``ensure_device_broker_seat`` are the two rows' ensures; release (``release_side_seats``), drain and
# the wake command run over the table.


def _ensure_side_seats(
    kind: SeatRoleSpec, tenant_id: str, *, requested_by: Optional[str], wait_timeout_seconds: float,
) -> Tuple[str, List[Dict[str, Any]], Dict[str, str]]:
    """Start or wake ``tenant_id``'s seats of the on-demand role ``kind`` and wait until each takes work.

    Each seat starts under its own lock, side by side, so a release cannot
    release a seat this call is starting. The tenant, the seats that started
    and the errors of those that did not; raises when none started.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    tid = normalize_tenant_id(tenant_id)
    domain = _tenant_domain(tid)
    if domain is None:
        raise RuntimeError(f"Tenant {tid!r} has no compute domain; provision it before ensuring a {kind.noun}")
    backend = get_lifecycle_service()._backend
    seat_ids = kind.ids_for(tid, domain)

    def _one(seat_id: str) -> Dict[str, Any]:
        with _TenantSeatLock(tid, seat_id=seat_id, wait_seconds=wait_timeout_seconds,
                             ttl_seconds=int(wait_timeout_seconds * 3) + 60):
            return _start_on_demand_seat_locked(kind, tid, seat_id, backend, domain, wait_timeout_seconds=wait_timeout_seconds)

    outcomes = portal_run_many(_one, [(seat_id,) for seat_id in seat_ids])
    seats: List[Dict[str, Any]] = []
    errors: Dict[str, str] = {}
    for seat_id, outcome in zip(seat_ids, outcomes):
        if isinstance(outcome, BaseException):
            errors[seat_id] = f"{type(outcome).__name__}: {outcome}"
            logger.error(f"ensure_{kind.name}_seat_failed", tenant_id=tid, seat_id=seat_id, error=errors[seat_id])
        else:
            seats.append(outcome)
    publish_now(f"ensure_{kind.name}_seat", tenant_id=tid)
    if not seats:
        raise RuntimeError(f"no {kind.noun} of tenant {tid!r} started: {errors}")
    logger.info(f"ensure_{kind.name}_seat_completed", tenant_id=tid, seats=[s["worker_id"] for s in seats],
                failed=sorted(errors), requested_by=requested_by)
    return tid, seats, errors


def _start_on_demand_seat_locked(
    kind: SeatRoleSpec, tid: str, seat_id: str, backend: Any, domain: Any, *, wait_timeout_seconds: float,
) -> Dict[str, Any]:
    """Start or wake one seat of ``kind`` and wait until it serves its component; the caller holds its lock."""
    start = SeatStart(role=kind.name, seat_id=seat_id, tenant_id=tid, **kind.start_options(domain))
    answer = _start_side_seat_locked(
        tid, seat_id, backend, lambda: start_gated(backend, start),
        component=kind.component, wait_timeout_seconds=wait_timeout_seconds,
    )
    return {"tenant_id": tid, "worker_id": seat_id, "path": answer.get("note") or answer.get("method"),
            "start": answer}


def _rewake_on_demand_seat(kind: SeatRoleSpec, tenant_id: str, record: Any, backend: Any) -> Any:
    """Start a released on-demand seat (media, the device broker) again; the caller holds the seat's own lock."""
    domain = _tenant_domain(tenant_id)
    if domain is None:
        raise RuntimeError(f"tenant {tenant_id!r} has no compute domain")
    return _start_on_demand_seat_locked(kind, tenant_id, record.seat_id, backend, domain, wait_timeout_seconds=90.0)


def drain_side_seat(kind: SeatRoleSpec, tenant_id: str, seat_id: str) -> Dict[str, Any]:
    """Drain one seat of ``kind`` for the roll (its hibernate finishes what it holds); it is not started again.

    It runs only on demand: the next command for its component wakes it,
    and that start restores the golden of this host's build.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.worker_readiness import get_readiness_service

    tid = normalize_tenant_id(tenant_id)
    lifecycle = get_lifecycle_service()
    started = time.monotonic()
    with _TenantSeatLock(tid, seat_id=seat_id, wait_seconds=_ROLL_LOCK_WAIT_S, ttl_seconds=_LINKED_SEAT_LOCK_TTL_S):
        _leave_routing(tid, [seat_id], "seat_roll")
        method, answer = _drain(lifecycle._backend, seat_id, tid)
        if answer.get("success"):
            _retire_row(get_readiness_service(), seat_id)
        else:
            _back_to_routing(tid, [seat_id])
    publish_now("seat_roll", tenant_id=tid)
    return _drain_report(f"drain_{kind.name}_seat", seat_id, tid, method, answer, started)


def ensure_media_seats(
    *,
    tenant_id: str,
    requested_by: Optional[str] = None,
    wait_timeout_seconds: float = 90.0,
) -> Dict[str, Any]:
    """Start or wake ``tenant_id``'s media seats and wait until each takes work.

    The tenant's record names how many (``media_seats``, capped by
    ``MOTET_MAX_MEDIA_SEATS_PER_TENANT``); they start side by side. A seat
    that fails to start is reported; the ensure fails only when none takes
    work.
    """
    tid, seats, errors = _ensure_side_seats(MEDIA, tenant_id, requested_by=requested_by,
                                            wait_timeout_seconds=wait_timeout_seconds)
    return {"tenant_id": tid, "seats": seats, "errors": errors}


def ensure_device_broker_seat(
    *,
    tenant_id: str,
    requested_by: Optional[str] = None,
    wait_timeout_seconds: float = 90.0,
) -> Dict[str, Any]:
    """Start or wake ``tenant_id``'s device broker seat and wait until it serves core.device.

    One per tenant. Its devices stay connected to the relay while it is
    released and attach again when it wakes.
    """
    _tid, seats, _errors = _ensure_side_seats(DEVICE_BROKER, tenant_id, requested_by=requested_by,
                                              wait_timeout_seconds=wait_timeout_seconds)
    return seats[0]


# --- a tenant's own Valkey: one seat per tenant, its AOF on a volume of its own ---

# How long a tenant Valkey's ensure or sleep waits for another change to the same seat.
_VALKEY_SEAT_LOCK_WAIT_S = 60.0


def ensure_tenant_valkey_seat(*, tenant_id: str, password: str, size_class: str = VALKEY_DEFAULT_CLASS) -> Dict[str, Any]:
    """Start or wake ``tenant_id``'s Valkey and wait until it serves; where the host's gateway reaches it (``service``).

    Under the seat's own lock, through ``start_gated``, which waits on no
    record restore for this seat: it is where they are restored to. Its volume is named after the seat, so
    every start finds the tenant's AOF; a warm version resumes Valkey, the
    class's golden starts it cold on the volume. Raises when the start fails.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    tid = normalize_tenant_id(tenant_id)
    seat_id = valkey_seat_id(tid)
    start = SeatStart(role=VALKEY_SEAT_ROLE, seat_id=seat_id, tenant_id=tid,
                      options={"volume_id": seat_id, "size_class": size_class, "valkey_password": password})
    asked = time.monotonic()
    with _TenantSeatLock(tid, seat_id=seat_id, wait_seconds=_VALKEY_SEAT_LOCK_WAIT_S,
                         ttl_seconds=int(_VALKEY_SEAT_LOCK_WAIT_S * 3)):
        locked = time.monotonic()
        answer = start_gated(get_lifecycle_service()._backend, start)
        started = time.monotonic()
    if not answer.get("success"):
        raise RuntimeError(f"tenant {tid!r}'s Valkey seat {seat_id} did not start: {answer.get('error') or answer.get('note')}")
    # ``lock_wait_ms`` is the wait for the seat's own lock and ``start_ms`` the backend's start, the host's included.
    logger.info("tenant_valkey_seat_ensured", tenant_id=tid, seat_id=seat_id, note=answer.get("note"),
                snapshot_id=answer.get("snapshot_id"), wake_seconds=answer.get("wake_seconds"),
                lock_wait_ms=int((locked - asked) * 1000), start_ms=int((started - locked) * 1000))
    return {"tenant_id": tid, "seat_id": seat_id, "service": answer.get("service") or {},
            "snapshot_id": answer.get("snapshot_id") or "", "note": answer.get("note") or "started"}


def sleep_tenant_valkey_seat(
    *, tenant_id: str, force: bool = False, quiesce_wait_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Put ``tenant_id``'s Valkey to sleep: hibernated with its memory where its host can, else stopped with its volume.

    ``outcome: busy`` (still running) while its gateway's clients use it, unless ``force``.
    ``quiesce_wait_seconds``: how long its host waits for the guest to quiesce before it stops it with the volume kept.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    tid = normalize_tenant_id(tenant_id)
    seat_id = valkey_seat_id(tid)
    with _TenantSeatLock(tid, seat_id=seat_id, wait_seconds=_VALKEY_SEAT_LOCK_WAIT_S,
                         ttl_seconds=int(_VALKEY_SEAT_LOCK_WAIT_S * 3)):
        answer = release_on_backend(get_lifecycle_service()._backend, seat_id, tid, force=force,
                                    quiesce_wait_seconds=quiesce_wait_seconds)
        return {**answer, "seat_id": seat_id}


def discard_tenant_valkey_seat(*, tenant_id: str) -> Dict[str, Any]:
    """Stop ``tenant_id``'s Valkey and forget its volume and warm versions: a deleted tenant's data goes with it."""
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service

    tid = normalize_tenant_id(tenant_id)
    seat_id = valkey_seat_id(tid)
    with _TenantSeatLock(tid, seat_id=seat_id, wait_seconds=_VALKEY_SEAT_LOCK_WAIT_S,
                         ttl_seconds=int(_VALKEY_SEAT_LOCK_WAIT_S * 3)):
        return {**get_lifecycle_service()._backend.discard_seat(seat_id, seat_id), "seat_id": seat_id}


# --- the roll after a deploy: one seat out of service without cutting its work ---


# How long a roll step waits for another change to the same tenant or seat.
_ROLL_LOCK_WAIT_S = 60.0


def _drain(backend: Any, seat_id: str, tid: str) -> Tuple[str, Dict[str, Any]]:
    """Take ``seat_id`` down the way that drains it: a release (``release_on_backend``; a hibernate quiesces the guest).

    The outcome (``hibernated``, ``stopped``, ``discarded``; "" when the
    release failed and nothing happened) and the answer; never raises (a
    failure is logged and is the answer).
    """
    try:
        answer = release_on_backend(backend, seat_id, tid)
    except Exception as exc:
        logger.error("seat_drain_failed", seat_id=seat_id, tenant_id=tid, error=str(exc),
                     error_type=type(exc).__name__, exc_info=True)
        return "", {"success": False, "error": f"{type(exc).__name__}: {exc}"}
    return (answer_outcome(answer, seat_id) if answer.get("success") else ""), answer


def _drain_report(event: str, seat_id: str, tid: str, method: str, answer: Dict[str, Any], started: float,
                  **extra: Any) -> Dict[str, Any]:
    """A drain's outcome for the roll, logged as ``event`` (a warning when it or the wake after it failed)."""
    ok = bool(answer.get("success"))
    out = {"seat_id": seat_id, "tenant_id": tid, "method": method, "success": ok,
           "error": "" if ok else str(answer.get("error") or answer.get("note") or "drain failed"),
           "seconds": round(time.monotonic() - started, 2), **extra}
    (logger.info if ok and not out.get("wake_error") else logger.warning)(event, **out)
    return out


def drain_worker_seat(tenant_id: str, worker_id: str) -> Dict[str, Any]:
    """Take one worker seat out of service without cutting its work, its record with it.

    Routing skips it first (it keeps reading its stream until it stops);
    the hibernate then drains it: the guest stops reading, finishes its
    in-flight commands within ``MOTET_FC_DRAIN_TIMEOUT`` and fails and
    acknowledges the rest. Its snapshot is from the build it ran, older
    than the host's, so no wake restores it; its record goes. A drain that
    fails puts the seat back into routing.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.worker_readiness import get_readiness_service

    tid = normalize_tenant_id(tenant_id)
    lifecycle = get_lifecycle_service()
    started = time.monotonic()
    with _TenantSeatLock(tid, wait_seconds=_ROLL_LOCK_WAIT_S, ttl_seconds=_LINKED_SEAT_LOCK_TTL_S):
        _leave_routing(tid, [worker_id], "seat_roll")
        method, answer = _drain(lifecycle._backend, worker_id, tid)
        if answer.get("success"):
            _retire_row(get_readiness_service(), worker_id)
            if method == OUTCOME_HIBERNATED:
                get_seat_registry().record_discard(worker_id)
        else:
            _back_to_routing(tid, [worker_id])
    publish_now("seat_roll", tenant_id=tid)
    return _drain_report("drain_worker_seat", worker_id, tid, method, answer, started)


def drain_and_rewake_bundle_seat(tenant_id: str, seat_id: str) -> Dict[str, Any]:
    """Drain one bundle seat (its hibernate finishes its in-flight commands) and start it again on this host's build.

    Commands for the bundle that arrive in between wait on the seat's
    stream (its id does not change) and are read by the new start, which
    restores the golden: the seat's warm snapshot is from the older build.
    """
    from motet.core.distributed.seats.lifecycle import get_lifecycle_service
    from motet.core.distributed.seats.registry import get_seat_registry
    from motet.core.distributed.worker_readiness import get_readiness_service

    tid = normalize_tenant_id(tenant_id)
    lifecycle = get_lifecycle_service()
    record = get_seat_registry().get(seat_id)
    if record is None:
        return {"seat_id": seat_id, "tenant_id": tid, "success": False, "error": "no seat record"}
    started = time.monotonic()
    extra: Dict[str, Any] = {}
    with _TenantSeatLock(tid, seat_id=seat_id, wait_seconds=_ROLL_LOCK_WAIT_S, ttl_seconds=_LINKED_SEAT_LOCK_TTL_S):
        _leave_routing(tid, [seat_id], "seat_roll")
        method, answer = _drain(lifecycle._backend, seat_id, tid)
        if answer.get("success"):
            _retire_row(get_readiness_service(), seat_id)
            try:
                _rewake_bundle_seat(tid, record, lifecycle._backend)
            except Exception as exc:
                extra["wake_error"] = f"{type(exc).__name__}: {exc}"
                logger.error("drain_bundle_seat_rewake_failed", seat_id=seat_id, tenant_id=tid,
                             error=extra["wake_error"], exc_info=True)
        else:
            _back_to_routing(tid, [seat_id])
    publish_now("seat_roll", tenant_id=tid)
    extra["woken"] = bool(answer.get("success")) and "wake_error" not in extra
    return _drain_report("drain_and_rewake_bundle_seat", seat_id, tid, method, answer, started, **extra)
